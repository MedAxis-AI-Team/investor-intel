from __future__ import annotations

import contextlib
import logging
import uuid

import anthropic
import asyncpg
import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.routers.analyze_signal import router as analyze_signal_router
from app.api.routers.generate_digest import router as generate_digest_router
from app.api.routers.health import router as health_router
from app.api.routers.ingest_investor import router as ingest_investor_router
from app.api.routers.score_grants import router as score_grants_router
from app.api.routers.score_investors import router as score_investors_router
from app.api.deps import require_api_key
from app.config import get_settings
from app.infra.logging import redact_headers
from app.models.common import ApiError, ApiResponse
from app.services.llm_client import LlmRetryExhaustedError

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = get_settings()
        if not settings.anthropic_api_key.strip():
            raise RuntimeError("ANTHROPIC_API_KEY is required")
        if settings.database_url:
            pool = await asyncpg.create_pool(settings.database_url, min_size=2, max_size=10, ssl="require")
            app.state.db_pool = pool
            try:
                yield
            finally:
                await pool.close()
        else:
            yield

    app = FastAPI(
        title="Investor Intelligence API",
        version="0.2.0",
        summary="LLM-powered investor intelligence for MedAxis advisory workflows.",
        description=(
            "Stateless FastAPI service called from N8N workflows. "
            "Handles investor scoring (6-axis weighted model with profile-aware prompt branching), "
            "signal analysis (SEC, news, X/Grok), weekly digest generation, grant scoring, "
            "and client investor ingestion. "
            "All endpoints return `ApiResponse[T]` with `success`, `request_id`, `data`, and `error` fields. "
            "Every endpoint except `/health` requires the `X-API-Key` header."
        ),
        docs_url="/",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def add_request_id(request: Request, call_next):
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.info(
            "http_exception",
            extra={
                "path": request.url.path,
                "method": request.method,
                "status_code": exc.status_code,
                "headers": redact_headers(dict(request.headers)),
                "request_id": request_id,
            },
        )
        body = ApiResponse[dict](
            success=False,
            request_id=request_id,
            error=ApiError(code="http_error", message=str(exc.detail)),
        )
        return JSONResponse(status_code=exc.status_code, content=body.model_dump())

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        body = ApiResponse[dict](
            success=False,
            request_id=request_id,
            error=ApiError(
            code="validation_error",
            message=f"{len(exc.errors())} validation error(s): {exc.errors()[0]['msg']}",
        ),
        )
        return JSONResponse(status_code=422, content=body.model_dump())

    @app.exception_handler(httpx.TimeoutException)
    async def llm_timeout_handler(request: Request, exc: httpx.TimeoutException) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.warning("llm_timeout", extra={"path": request.url.path, "request_id": request_id})
        body = ApiResponse[dict](
            success=False,
            request_id=request_id,
            error=ApiError(code="llm_timeout", message="LLM request timed out. Retry after a moment."),
        )
        return JSONResponse(status_code=504, content=body.model_dump())

    @app.exception_handler(LlmRetryExhaustedError)
    async def llm_retry_exhausted_handler(request: Request, exc: LlmRetryExhaustedError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.error(
            "llm_retry_exhausted",
            extra={"path": request.url.path, "request_id": request_id, "raw_preview": exc.raw[:200]},
        )
        body = ApiResponse[dict](
            success=False,
            request_id=request_id,
            error=ApiError(
                code="held_for_review",
                message="LLM output did not parse after retries. Flagged for manual review.",
            ),
        )
        return JSONResponse(status_code=200, content=body.model_dump())

    def _error(request: Request, status_code: int, code: str, message: str) -> JSONResponse:
        body = ApiResponse[dict](
            success=False,
            request_id=getattr(request.state, "request_id", None),
            error=ApiError(code=code, message=message),
        )
        return JSONResponse(status_code=status_code, content=body.model_dump())

    # Registered before the catch-all; Starlette picks the most specific class (MRO), so
    # APITimeoutError (a subclass of APIConnectionError) gets its own handler.
    @app.exception_handler(anthropic.APITimeoutError)
    async def anthropic_timeout_handler(request: Request, exc: anthropic.APITimeoutError) -> JSONResponse:
        logger.warning("llm_timeout", extra={"path": request.url.path, "request_id": getattr(request.state, "request_id", None)})
        return _error(request, 504, "llm_timeout", "LLM request timed out. Retry after a moment.")

    @app.exception_handler(anthropic.APIConnectionError)
    async def anthropic_connection_handler(request: Request, exc: anthropic.APIConnectionError) -> JSONResponse:
        logger.error("llm_unreachable", extra={"path": request.url.path, "request_id": getattr(request.state, "request_id", None)})
        return _error(request, 502, "llm_unreachable", "Could not reach the LLM provider. Retry after a moment.")

    @app.exception_handler(anthropic.APIStatusError)
    async def anthropic_status_handler(request: Request, exc: anthropic.APIStatusError) -> JSONResponse:
        logger.error(
            "llm_upstream_error",
            extra={"path": request.url.path, "request_id": getattr(request.state, "request_id", None), "upstream_status": exc.status_code},
        )
        if exc.status_code == 429 or exc.status_code == 529:
            return _error(request, 503, "llm_overloaded", "LLM provider is rate-limited or overloaded. Retry after a moment.")
        return _error(request, 502, "llm_upstream_error", f"LLM provider returned HTTP {exc.status_code}.")

    @app.exception_handler(asyncpg.PostgresError)
    @app.exception_handler(asyncpg.InterfaceError)  # connection/pool failures are not PostgresError subclasses
    async def db_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("db_error", extra={"path": request.url.path, "request_id": getattr(request.state, "request_id", None)})
        return _error(request, 503, "db_error", f"Database error ({type(exc).__name__}).")

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.exception(
            "unhandled_exception",
            extra={
                "path": request.url.path,
                "method": request.method,
                "request_id": request_id,
            },
        )
        body = ApiResponse[dict](
            success=False,
            request_id=request_id,
            # Exception class only (no message) so callers can tell failures apart without leaking data.
            error=ApiError(code="internal_error", message=f"internal server error ({type(exc).__name__})"),
        )
        return JSONResponse(status_code=500, content=body.model_dump())

    app.include_router(health_router)
    auth = [Depends(require_api_key)]
    app.include_router(score_investors_router, dependencies=auth)
    app.include_router(analyze_signal_router, dependencies=auth)
    app.include_router(generate_digest_router, dependencies=auth)
    app.include_router(score_grants_router, dependencies=auth)
    app.include_router(ingest_investor_router, dependencies=auth)

    return app


app = create_app()
