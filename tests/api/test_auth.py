from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import create_app
from app.main_deps import get_llm_client
from tests.conftest import _FakeLlmClient

_BODY = {"client": {"name": "C", "thesis": "t"}, "investors": [{"name": "Firm A"}]}


@pytest.fixture()
def keyed_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("API_KEY", "s3cret")
    get_settings.cache_clear()
    app = create_app()
    app.dependency_overrides[get_llm_client] = lambda: _FakeLlmClient()
    return TestClient(app)


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}])
def test_rejects_missing_or_wrong_key(keyed_client: TestClient, headers: dict) -> None:
    res = keyed_client.post("/score-investors", json=_BODY, headers=headers)
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "http_error"
    assert res.json()["request_id"]


def test_accepts_correct_key(keyed_client: TestClient) -> None:
    res = keyed_client.post("/score-investors", json=_BODY, headers={"X-API-Key": "s3cret"})
    assert res.status_code == 200


def test_health_stays_open(keyed_client: TestClient) -> None:
    assert keyed_client.get("/health").status_code == 200


def test_production_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("API_KEY", raising=False)
    with pytest.raises(ValueError, match="API_KEY"):
        Settings(_env_file=None)


def test_non_ascii_key_header_is_401_not_500(keyed_client: TestClient) -> None:
    res = keyed_client.post("/score-investors", json=_BODY, headers={"X-API-Key": "caf\xe9".encode("latin-1")})
    assert res.status_code == 401


def test_configured_key_with_trailing_whitespace_still_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_KEY", "s3cret\n")
    get_settings.cache_clear()
    app = create_app()
    app.dependency_overrides[get_llm_client] = lambda: _FakeLlmClient()
    res = TestClient(app).post("/score-investors", json=_BODY, headers={"X-API-Key": "s3cret"})
    assert res.status_code == 200


@pytest.mark.parametrize("path", ["/", "/openapi.json"])
def test_docs_stay_public(keyed_client: TestClient, path: str) -> None:
    assert keyed_client.get(path).status_code == 200
