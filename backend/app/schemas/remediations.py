from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.enums import RemediationAction, RemediationStatus, RiskLevel, ServiceKind


class ActionOut(BaseModel):
    action: RemediationAction
    title: str
    description: str
    applies_to: list[ServiceKind]
    applicable_services: list[str]
    min_risk: RiskLevel
    needs_replicas: bool


class RemediationCreate(BaseModel):
    """A remediation proposed by a human. It still needs an approval to run."""

    action: RemediationAction
    target_service: str = Field(min_length=1, max_length=64)
    replicas: int | None = Field(default=None, ge=1, le=20, description="scale_service only")
    rationale: str = Field(min_length=1, max_length=500)
    risk: RiskLevel = RiskLevel.MEDIUM


class ApproveIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class RejectIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class RemediationOut(BaseModel):
    id: UUID
    incident_id: UUID
    incident_ref: str
    action: RemediationAction
    target_service: str
    params: dict[str, Any]
    status: RemediationStatus
    source: str
    proposed_by: str
    rationale: str
    risk: RiskLevel
    evidence: list[str]
    report_id: UUID | None
    impact: list[str] = Field(description="Expected effect on the fleet as it is now")
    preconditions: dict[str, Any]
    decided_by: str | None
    decided_at: datetime | None
    decision_note: str | None
    started_at: datetime | None
    finished_at: datetime | None
    result: dict[str, Any] | None
    error: str | None
    created_at: datetime


class AuditEntryOut(BaseModel):
    id: int
    ts: datetime
    actor: str
    action: str
    entity: str
    entity_id: str
    incident_id: UUID | None
    payload: dict[str, Any]
