from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


BriefText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
ReferenceId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference: ReferenceId
    supports: BriefText


class AgentCaseBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generation_mode: Literal["model", "fallback"]
    event_summary: BriefText
    priority_reason: BriefText
    suggested_checklist: list[BriefText] = Field(default_factory=list, max_length=8)
    questions_for_staff: list[BriefText] = Field(default_factory=list, max_length=8)
    follow_up_drafts: list[BriefText] = Field(default_factory=list, max_length=8)
    evidence: list[EvidenceReference] = Field(min_length=1, max_length=20)
    limitations: list[BriefText] = Field(default_factory=list, max_length=8)


class UnsupportedEvidenceReference(ValueError):
    pass


def validate_agent_reference_ids(
    brief: AgentCaseBrief,
    allowed_references: set[str],
) -> AgentCaseBrief:
    unsupported = sorted(
        item.reference for item in brief.evidence if item.reference not in allowed_references
    )
    if unsupported:
        raise UnsupportedEvidenceReference(f"Agent 引用了不存在的证据：{', '.join(unsupported)}")
    return brief
