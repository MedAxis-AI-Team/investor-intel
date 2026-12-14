from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import create_app
from app.main_deps import get_llm_client
from app.models.score_investors import InvestorInput, InvestorScoreBreakdown, ScoringPolicy
from app.services.anthropic_client import AnthropicLlmClient
from app.services.scoring_service import ScoreWeights, _policy_weighted_overall, _weighted_overall

_PAYLOAD = {
    "thesis_alignment": 80, "stage_fit": 80, "check_size_fit": 80,
    "scientific_regulatory_fit": 80, "recency": 80, "geography": 90,
    "outreach_angle": "x", "avoid": "y", "suggested_contact": "Not identified",
    "confidence_score": 0.8, "evidence_urls": [], "notes": None,
    "narrative_summary": "z", "top_claims": ["a", "b", "c"],
}
_WEIGHTS = ScoreWeights(0.30, 0.25, 0.15, 0.15, 0.10, 0.05)


def _post(monkeypatch: pytest.MonkeyPatch, payload: dict, client_geography: str | None):
    async def _fake_json_call(self, *, system: str, user: str) -> dict:
        return payload

    monkeypatch.setattr(AnthropicLlmClient, "_json_call", _fake_json_call)
    app = create_app()
    app.dependency_overrides[get_llm_client] = lambda: AnthropicLlmClient(settings=get_settings())
    client = {"name": "C", "thesis": "Phase 2 oncology antibody.", "geography": client_geography}
    body = {"client": client, "investors": [{"name": "Kerna", "notes": "Leads $3-5M seed rounds in Boston."}]}
    data = TestClient(app).post("/score-investors", json=body).json()["data"]
    return data["advisor_data"][0]["full_axis_breakdown"]["geography"], data["results"][0]["dimension_strengths"]


@pytest.mark.parametrize("client_geography", [None, "", "   "])
def test_no_client_geography_forces_null_even_if_llm_scores_it(monkeypatch, client_geography) -> None:
    geo, strengths = _post(monkeypatch, _PAYLOAD, client_geography)
    assert geo is None and strengths["geographic_proximity"] == "Unverified"


def test_geography_kept_when_client_and_llm_both_have_it(monkeypatch) -> None:
    geo, strengths = _post(monkeypatch, _PAYLOAD, "Boston, MA")
    assert geo == 90 and strengths["geographic_proximity"] == "High"


@pytest.mark.parametrize("value", [None, "N/A", "unknown"])
def test_llm_null_or_junk_geography_becomes_unverified(monkeypatch, value) -> None:
    geo, strengths = _post(monkeypatch, {**_PAYLOAD, "geography": value}, "Boston, MA")
    assert geo is None and strengths["geographic_proximity"] == "Unverified"


def test_null_geography_redistributes_weight() -> None:
    b = InvestorScoreBreakdown(thesis_alignment=80, stage_fit=80, check_size_fit=80,
                               scientific_regulatory_fit=80, recency=80, geography=None)
    assert _weighted_overall(breakdown=b, weights=_WEIGHTS) == 80


def test_policy_geography_component_drops_out() -> None:
    b = InvestorScoreBreakdown(thesis_alignment=80, stage_fit=60, check_size_fit=80,
                               scientific_regulatory_fit=80, recency=80, geography=None)
    policy = ScoringPolicy(policy_components=[{"axis": "thesis_alignment", "weight": 0.5},
                                              {"axis": "geography", "weight": 0.5}])
    assert _policy_weighted_overall(breakdown=b, policy=policy, investor=InvestorInput(name="K")) == 80
