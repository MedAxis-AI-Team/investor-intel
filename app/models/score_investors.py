from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.config import DEFAULT_SCHEMA_VERSION
from app.models.common import Confidence
from app.models.ingest_investor import EventType, OutcomeType
from app.services._field_limits import (
    AVOID_MAX,
    EVIDENCE_URLS_MAX,
    NARRATIVE_MAX,
    NOTES_MAX,
    OUTREACH_MAX,
    POLICY_GUIDANCE_MAX,
    POLICY_REASON_MAX,
    POLICY_TERM_MAX,
    TOP_CLAIMS_MAX,
)
from app.services._llm_normalizers import sanitize_freeform_field

PipelineStatus = Literal[
    "uncontacted",
    "outreach_sent",
    "meeting_scheduled",
    "active_dialogue",
    "passed",
    "committed",
]

InvestorSource = Literal["discovery", "client_provided"]
InvestorTier = Literal["Tier 1", "Tier 2", "Below Threshold"]
DimensionLevel = Literal["High", "Medium", "Low"]
InvestorType = Literal["vc", "cvc", "angel", "family_office", "grant", "accelerator", "other"]

ClientProfileType = Literal[
    "therapeutic",
    "medical_device",
    "diagnostics",
    "digital_health",
    "service_cro",
    "platform_tools",
]

ScoringModifier = Literal["ai_enabled", "rpm_saas", "cross_border_ca", "ruo_no_reg"]

AxisName = Literal[
    "thesis_alignment",
    "stage_fit",
    "check_size_fit",
    "scientific_regulatory_fit",
    "recency",
    "geography",
]


class SoftBoost(BaseModel):
    term: str = Field(min_length=1, max_length=POLICY_TERM_MAX)
    multiplier: float = Field(ge=0.1, le=3.0)


class PolicyComponent(BaseModel):
    axis: AxisName
    weight: float = Field(gt=0.0)
    guidance: str | None = Field(default=None, max_length=POLICY_GUIDANCE_MAX)
    soft_boosts: list[SoftBoost] = Field(default_factory=list, max_length=5)

    @field_validator("guidance", mode="before")
    @classmethod
    def _sanitize_guidance(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return sanitize_freeform_field(v, max_chars=POLICY_GUIDANCE_MAX, field_name="guidance")


class HardExclusion(BaseModel):
    match_term: str = Field(min_length=1, max_length=POLICY_TERM_MAX)
    reason: str | None = Field(default=None, max_length=POLICY_REASON_MAX)


class CapitalChannel(BaseModel):
    match_term: str = Field(min_length=1, max_length=POLICY_TERM_MAX)
    multiplier: float = Field(ge=0.1, le=3.0)
    reason: str | None = Field(default=None, max_length=POLICY_REASON_MAX)


class ScoringPolicy(BaseModel):
    version: str = Field(default="1.0", max_length=32)
    policy_components: list[PolicyComponent] = Field(min_length=1, max_length=6)
    hard_exclusions: list[HardExclusion] | None = Field(default=None, max_length=20)
    capital_channels: list[CapitalChannel] | None = Field(default=None, max_length=10)

    @field_validator("policy_components")
    @classmethod
    def _no_duplicate_axes(cls, v: list[PolicyComponent]) -> list[PolicyComponent]:
        axes = [c.axis for c in v]
        if len(axes) != len(set(axes)):
            raise ValueError("Duplicate axes in policy_components are not allowed")
        return v


class ClientProfile(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    thesis: str = Field(min_length=1, max_length=4000)
    geography: str | None = Field(default=None, max_length=200)
    funding_target: str | None = Field(default=None, max_length=50)
    competitor_watchlist: list[str] = Field(default_factory=list, max_length=10)
    client_profile: ClientProfileType = "therapeutic"
    modifiers: list[ScoringModifier] = Field(default_factory=list)


class InvestorInput(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    website: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=2000)
    pipeline_status: PipelineStatus | None = Field(default=None)
    investor_type: InvestorType | None = Field(default=None)


class ScoreInvestorsRequest(BaseModel):
    schema_version: str = Field(default=DEFAULT_SCHEMA_VERSION, max_length=32)
    client: ClientProfile
    investors: list[InvestorInput] = Field(min_length=1, max_length=50)
    client_id: str | None = Field(default=None, max_length=200)
    # Raw dict — validated lazily in the service so invalid policies fall back gracefully
    scoring_policy: dict | None = Field(default=None)


# ── Raw axis breakdown (internal only) ─────────────────────────────────────

class InvestorScoreBreakdown(BaseModel):
    thesis_alignment: int = Field(ge=0, le=100)
    stage_fit: int = Field(ge=0, le=100)
    check_size_fit: int | None = Field(default=None, ge=0, le=100)  # null = no check-size evidence
    scientific_regulatory_fit: int | None = Field(default=None, ge=0, le=100)
    recency: int = Field(ge=0, le=100)
    geography: int | None = Field(default=None, ge=0, le=100)  # null = no location evidence or no client geography


# ── Client-facing score ─────────────────────────────────────────────────────

class DimensionStrengths(BaseModel):
    strategic_fit: DimensionLevel
    stage_relevance: DimensionLevel
    capital_alignment: DimensionLevel | Literal["Unverified"]  # Unverified = founder should confirm check size
    scientific_depth: DimensionLevel | None  # null when scientific_regulatory_fit not scored
    market_activity: DimensionLevel
    geographic_proximity: DimensionLevel | Literal["Unverified"]  # Unverified = investor or client location unknown


class InvestorInteractionBrief(BaseModel):
    date: date | None
    event_type: EventType
    summary: str
    outcome: OutcomeType | None


class InvestorScore(BaseModel):
    investor: InvestorInput
    composite_score: int = Field(ge=0, le=100)
    investor_tier: InvestorTier
    investor_source: InvestorSource
    confidence: Confidence
    suggested_contact: str = Field(max_length=200)
    evidence_urls: list[str] = Field(default_factory=list, max_length=EVIDENCE_URLS_MAX)
    dimension_strengths: DimensionStrengths
    narrative_summary: str = Field(max_length=NARRATIVE_MAX)
    top_claims: list[str] = Field(default_factory=list, max_length=TOP_CLAIMS_MAX)
    interactions: list[InvestorInteractionBrief] = Field(default_factory=list, max_length=50)


# ── Internal advisor score ──────────────────────────────────────────────────

class InvestorAdvisorScore(BaseModel):
    investor_name: str
    outreach_angle: str = Field(max_length=OUTREACH_MAX)
    avoid: str | None = Field(default=None, max_length=AVOID_MAX)
    re_engagement_notes: str | None = Field(default=None, max_length=NOTES_MAX)
    full_axis_breakdown: InvestorScoreBreakdown
    notes: str | None = Field(default=None, max_length=NOTES_MAX)
    evidence_urls: list[str] = Field(default_factory=list, max_length=EVIDENCE_URLS_MAX)


# ── Version bundle ──────────────────────────────────────────────────────────

class VersionBundle(BaseModel):
    scoring_policy_version: str
    endpoint_version: str
    prompt_version: str
    model_version: str


# ── Response ────────────────────────────────────────────────────────────────

class ScoreInvestorsResponse(BaseModel):
    schema_version: str = Field(default=DEFAULT_SCHEMA_VERSION, max_length=32)
    results: list[InvestorScore]
    advisor_data: list[InvestorAdvisorScore]
    version_bundle: VersionBundle
