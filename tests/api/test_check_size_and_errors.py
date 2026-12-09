from __future__ import annotations

import anthropic
import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import create_app
from app.main_deps import get_llm_client
from app.models.score_investors import InvestorScoreBreakdown
from app.models.score_investors import InvestorInput, ScoringPolicy
from app.services._llm_normalizers import has_check_size_evidence, nullable_score
from app.services.anthropic_client import AnthropicLlmClient
from app.services.scoring_service import ScoreWeights, _policy_weighted_overall, _weighted_overall

_BODY = {"client": {"name": "C", "thesis": "Phase 2 oncology antibody."}, "investors": [{"name": "Kerna"}]}
_PAYLOAD = {
    "thesis_alignment": 80, "stage_fit": 80, "check_size_fit": 70,
    "scientific_regulatory_fit": 80, "recency": 80, "geography": 80,
    "outreach_angle": "x", "avoid": "y", "suggested_contact": "Not identified",
    "confidence_score": 0.8, "evidence_urls": [], "notes": None,
    "narrative_summary": "z", "top_claims": ["a", "b", "c"],
}
_WEIGHTS = ScoreWeights(0.30, 0.25, 0.15, 0.15, 0.10, 0.05)


@pytest.mark.parametrize(("notes", "expected"), [
    (None, False),
    ("Seed-stage biotech VC in Boston.", False),
    ("Typical check $2-5M.", True),
    ("Writes 500k first tickets.", True),
    ("Invests 500,000 in seed rounds.", True),
    ("Writes a cheque of 2m.", True),
    ("Check size unknown.", True),  # mentioned → the LLM decides, and is told to return null
])
def test_has_check_size_evidence(notes: str | None, expected: bool) -> None:
    assert has_check_size_evidence(notes) is expected


def test_null_check_size_redistributes_weight() -> None:
    b = InvestorScoreBreakdown(
        thesis_alignment=80, stage_fit=80, check_size_fit=None,
        scientific_regulatory_fit=80, recency=80, geography=80,
    )
    assert _weighted_overall(breakdown=b, weights=_WEIGHTS) == 80


def _client_with_real_llm(monkeypatch: pytest.MonkeyPatch, payload: dict) -> TestClient:
    async def _fake_json_call(self, *, system: str, user: str) -> dict:
        return payload

    monkeypatch.setattr(AnthropicLlmClient, "_json_call", _fake_json_call)
    app = create_app()
    app.dependency_overrides[get_llm_client] = lambda: AnthropicLlmClient(settings=get_settings())
    return TestClient(app)


def test_silent_notes_give_unverified_check_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kerna case: the LLM guessed 70 with no check-size evidence in the notes."""
    res = _client_with_real_llm(monkeypatch, _PAYLOAD).post("/score-investors", json=_BODY)
    data = res.json()["data"]
    assert data["advisor_data"][0]["full_axis_breakdown"]["check_size_fit"] is None
    assert data["results"][0]["dimension_strengths"]["capital_alignment"] == "Unverified"
    assert data["results"][0]["composite_score"] == 80


def test_check_size_kept_when_notes_have_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {**_BODY, "investors": [{"name": "Kerna", "notes": "Leads $3-5M seed rounds."}]}
    res = _client_with_real_llm(monkeypatch, _PAYLOAD).post("/score-investors", json=body)
    assert res.json()["data"]["advisor_data"][0]["full_axis_breakdown"]["check_size_fit"] == 70


class _RaisingLlm:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def score_investor(self, **kwargs):
        raise self._exc


def _post_with(exc: Exception) -> httpx.Response:
    app = create_app()
    app.dependency_overrides[get_llm_client] = lambda: _RaisingLlm(exc)
    return TestClient(app, raise_server_exceptions=False).post("/score-investors", json=_BODY)


_REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.parametrize(("exc", "status", "code"), [
    (anthropic.RateLimitError("x", response=httpx.Response(429, request=_REQ), body=None), 503, "llm_overloaded"),
    (anthropic.InternalServerError("x", response=httpx.Response(500, request=_REQ), body=None), 502, "llm_upstream_error"),
    (anthropic.APIConnectionError(request=_REQ), 502, "llm_unreachable"),
    (anthropic.APITimeoutError(request=_REQ), 504, "llm_timeout"),
    (anthropic.APIStatusError("x", response=httpx.Response(529, request=_REQ), body=None), 503, "llm_overloaded"),
    (asyncpg.PostgresError(), 503, "db_error"),
    (asyncpg.InterfaceError("connection is closed"), 503, "db_error"),
    (RuntimeError("boom"), 500, "internal_error"),
])
def test_error_codes(exc: Exception, status: int, code: str) -> None:
    res = _post_with(exc)
    assert res.status_code == status
    body = res.json()
    assert body["error"]["code"] == code
    assert body["request_id"]


def test_internal_error_names_exception_type_only() -> None:
    msg = _post_with(RuntimeError("secret detail")).json()["error"]["message"]
    assert "RuntimeError" in msg and "secret detail" not in msg


@pytest.mark.parametrize(("value", "expected"), [
    (70, 70), ("70", 70), (70.9, 70), (None, None), ("N/A", None), ("unknown", None), ("null", None),
    (True, None), (float("nan"), None), (float("inf"), None), (150, 100), (-5, 0), ([], None),
])
def test_nullable_score(value: object, expected: int | None) -> None:
    assert nullable_score(value) == expected


def test_non_numeric_check_size_does_not_crash_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {**_BODY, "investors": [{"name": "Kerna", "notes": "Leads $3-5M seed rounds."}]}
    res = _client_with_real_llm(monkeypatch, {**_PAYLOAD, "check_size_fit": "N/A"}).post("/score-investors", json=body)
    assert res.status_code == 200
    assert res.json()["data"]["advisor_data"][0]["full_axis_breakdown"]["check_size_fit"] is None


def test_out_of_range_check_size_is_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {**_BODY, "investors": [{"name": "Kerna", "notes": "Leads $3-5M seed rounds."}]}
    res = _client_with_real_llm(monkeypatch, {**_PAYLOAD, "check_size_fit": 150}).post("/score-investors", json=body)
    assert res.json()["data"]["advisor_data"][0]["full_axis_breakdown"]["check_size_fit"] == 100


def test_policy_with_only_unverified_check_size_is_not_zero() -> None:
    b = InvestorScoreBreakdown(
        thesis_alignment=80, stage_fit=60, check_size_fit=None,
        scientific_regulatory_fit=None, recency=70, geography=70,
    )
    policy = ScoringPolicy(policy_components=[{"axis": "check_size_fit", "weight": 1.0}])
    score = _policy_weighted_overall(breakdown=b, policy=policy, investor=InvestorInput(name="Kerna"))
    assert score == 70  # mean of the scored axes (80, 60, 70, 70), not 0


def test_all_scored_axes_zero_weight_does_not_divide_by_zero() -> None:
    b = InvestorScoreBreakdown(
        thesis_alignment=80, stage_fit=60, check_size_fit=None,
        scientific_regulatory_fit=None, recency=70, geography=70,
    )
    zero_except_check = ScoreWeights(0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    assert _weighted_overall(breakdown=b, weights=zero_except_check) == 70


def test_held_for_review_still_returns_200() -> None:
    from app.services.llm_client import LlmRetryExhaustedError

    res = _post_with(LlmRetryExhaustedError(raw="not json"))
    assert res.status_code == 200
    assert res.json()["error"]["code"] == "held_for_review"
