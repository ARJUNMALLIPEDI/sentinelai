"""Remediations (proposed actions and their approval/execution) and the audit log.

Two database-level guarantees back the approval flow:

* ``uq_remediations_one_in_flight`` — at most one approved-or-executing
  remediation per service, so two approvals can never race two actions onto
  the same service (say, a restart and a rollback at once).
* ``uq_remediations_report_item`` — a report's recommendation becomes at most
  one proposal, however many times proposals are synced.

``audit_log`` is append-only *in the database*: a trigger rejects UPDATE and
DELETE (migration 0005), so even a bug or a manual ``psql`` session can't
quietly rewrite who approved what. It has no foreign keys on purpose — the
record of an action must outlive the rows it describes.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.types import str_enum
from app.domain.enums import RemediationAction, RemediationStatus, RiskLevel


class Remediation(TimestampMixin, Base):
    __tablename__ = "remediations"
    __table_args__ = (
        Index(
            "uq_remediations_one_in_flight",
            "target_service_id",
            unique=True,
            postgresql_where=text("status IN ('approved', 'executing')"),
        ),
        UniqueConstraint("report_id", "report_index", name="uq_remediations_report_item"),
        Index("ix_remediations_incident_id", "incident_id"),
        Index("ix_remediations_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    target_service_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("services.id", ondelete="CASCADE"), nullable=False
    )
    action: Mapped[RemediationAction] = mapped_column(
        str_enum(RemediationAction, "remediation_action", 24), nullable=False
    )
    params: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    status: Mapped[RemediationStatus] = mapped_column(
        str_enum(RemediationStatus, "remediation_status"),
        nullable=False,
        default=RemediationStatus.PROPOSED,
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # agent | manual
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    risk: Mapped[RiskLevel] = mapped_column(str_enum(RiskLevel, "risk_level", 8), nullable=False)
    evidence: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    report_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("incident_reports.id", ondelete="SET NULL")
    )
    report_index: Mapped[int | None] = mapped_column(Integer)
    # State of the target when the proposal was made (e.g. the version a rollback
    # is meant to undo). The executor refuses to act if the fleet has moved on.
    preconditions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)


class AuditLogEntry(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_entity", "entity", "entity_id"),
        Index("ix_audit_log_incident_id", "incident_id"),
        Index("ix_audit_log_ts", "ts"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)  # e.g. remediation.approved
    entity: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    incident_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
