"""Remediations: review, approve, reject — and the audit log.

Reads are open like the rest of the API. Anything that can lead to a change in
the fleet (approve, reject, propose) requires an operator token, and the
operator's name — not a request field — is recorded as the actor.

Approval is synchronous and execution is not: a 202 means "approved and
queued". The worker executes it within a few seconds; poll the remediation (or
the incident timeline) for the outcome.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import Operator
from app.api.deps import get_app_settings, get_arq, get_db
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.domain.enums import RemediationStatus
from app.domain.remediations import TERMINAL
from app.models import Incident, Remediation
from app.remediation import catalog as actions
from app.remediation import service
from app.repositories import audit
from app.repositories import catalog as service_catalog
from app.repositories import incidents as incident_repo
from app.schemas.remediations import (
    ActionOut,
    ApproveIn,
    AuditEntryOut,
    RejectIn,
    RemediationCreate,
    RemediationOut,
)
from app.simulation.topology import FLEET

router = APIRouter(tags=["remediations"])
Db = Annotated[AsyncSession, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


async def _incident(db: AsyncSession, ref: str) -> Incident:
    inc = await incident_repo.get_incident(db, ref)
    if inc is None:
        raise NotFoundError(f"incident '{ref}' not found")
    return inc


async def _out(db: AsyncSession, rows: list[tuple[Remediation, str, int]]) -> list[RemediationOut]:
    _, desired = await service.catalog_state(db)
    out = []
    for rem, name, number in rows:
        impact: list[str] = []
        spec = service.SPECS.get(name)
        if spec is not None and rem.status not in TERMINAL:
            impact, _ = actions.assess(
                rem.action, spec, rem.params.get("replicas"), service.SPECS, desired, rem.risk
            )
        out.append(
            RemediationOut(
                id=rem.id,
                incident_id=rem.incident_id,
                incident_ref=f"INC-{number}",
                action=rem.action,
                target_service=name,
                params=rem.params,
                status=rem.status,
                source=rem.source,
                proposed_by=rem.proposed_by,
                rationale=rem.rationale,
                risk=rem.risk,
                evidence=rem.evidence,
                report_id=rem.report_id,
                impact=impact,
                preconditions=rem.preconditions,
                decided_by=rem.decided_by,
                decided_at=rem.decided_at,
                decision_note=rem.decision_note,
                started_at=rem.started_at,
                finished_at=rem.finished_at,
                result=rem.result,
                error=rem.error,
                created_at=rem.created_at,
            )
        )
    return out


async def _one(db: AsyncSession, rem_id: uuid.UUID) -> RemediationOut:
    row = await service.get_remediation(db, rem_id)
    if row is None:
        raise NotFoundError("remediation not found")
    return (await _out(db, [row]))[0]


@router.get("/remediations/actions", response_model=list[ActionOut])
async def list_actions() -> list[ActionOut]:
    """The fixed catalogue of actions, and which services each applies to."""
    return [
        ActionOut(
            action=a.action,
            title=a.title,
            description=a.description,
            applies_to=sorted(a.kinds),
            applicable_services=[s.name for s in FLEET if s.kind in a.kinds],
            min_risk=a.min_risk,
            needs_replicas=a.needs_replicas,
        )
        for a in actions.CATALOG.values()
    ]


@router.get("/remediations", response_model=list[RemediationOut])
async def list_remediations(
    db: Db,
    status_: Annotated[list[RemediationStatus] | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RemediationOut]:
    """Newest first. ``?status=proposed`` is the approval queue."""
    return await _out(db, await service.list_remediations(db, statuses=status_, limit=limit))


@router.get("/remediations/{remediation_id}", response_model=RemediationOut)
async def get_remediation(remediation_id: uuid.UUID, db: Db) -> RemediationOut:
    return await _one(db, remediation_id)


@router.get("/incidents/{ref}/remediations", response_model=list[RemediationOut])
async def incident_remediations(ref: str, db: Db) -> list[RemediationOut]:
    inc = await _incident(db, ref)
    return await _out(db, await service.list_remediations(db, incident_id=inc.id, limit=200))


@router.post(
    "/incidents/{ref}/remediations",
    response_model=RemediationOut,
    status_code=status.HTTP_201_CREATED,
)
async def propose_remediation(
    ref: str, body: RemediationCreate, db: Db, operator: Operator
) -> RemediationOut:
    """Propose an action by hand. It is not executed until someone approves it."""
    inc = await _incident(db, ref)
    if await service_catalog.get_service(db, body.target_service) is None:
        raise service.InvalidRemediationRequest(f"unknown service: {body.target_service}")
    try:
        rem = await service.propose(
            db,
            inc,
            action=body.action,
            target_service=body.target_service,
            replicas=body.replicas,
            rationale=body.rationale,
            risk=body.risk,
            source="manual",
            proposed_by=operator,
            now=datetime.now(UTC),
        )
    except actions.InvalidRemediationError as exc:
        raise service.InvalidRemediationRequest(str(exc)) from exc
    await db.commit()
    return await _one(db, rem.id)


@router.post(
    "/remediations/{remediation_id}/approve",
    response_model=RemediationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_remediation(
    remediation_id: uuid.UUID,
    db: Db,
    operator: Operator,
    settings: AppSettings,
    queue: Annotated[ArqRedis, Depends(get_arq)],
    body: ApproveIn | None = None,
) -> RemediationOut:
    """Approve and queue for execution. 409 if it is no longer proposed, has expired,
    or another action on the same service is already approved or running."""
    rem = await service.decide(
        db,
        remediation_id,
        approve=True,
        actor=operator,
        note=(body or ApproveIn()).note,
        now=datetime.now(UTC),
        settings=settings,
    )
    await db.commit()
    # The job id is derived from the remediation, so it can't be enqueued twice.
    await queue.enqueue_job("execute_remediation", str(rem.id), _job_id=f"rem-{rem.id}")
    return await _one(db, rem.id)


@router.post("/remediations/{remediation_id}/reject", response_model=RemediationOut)
async def reject_remediation(
    remediation_id: uuid.UUID, body: RejectIn, db: Db, operator: Operator, settings: AppSettings
) -> RemediationOut:
    rem = await service.decide(
        db,
        remediation_id,
        approve=False,
        actor=operator,
        note=body.reason,
        now=datetime.now(UTC),
        settings=settings,
    )
    await db.commit()
    return await _one(db, rem.id)


@router.get("/audit", response_model=list[AuditEntryOut])
async def audit_log(
    db: Db,
    entity: str | None = None,
    entity_id: str | None = None,
    incident: Annotated[str | None, Query(description="INC-n, n or UUID")] = None,
    actor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AuditEntryOut]:
    """Append-only record of remediation proposals, decisions and executions."""
    incident_id = (await _incident(db, incident)).id if incident else None
    rows = await audit.entries(
        db,
        entity=entity,
        entity_id=entity_id,
        incident_id=incident_id,
        actor=actor,
        limit=limit,
    )
    return [AuditEntryOut.model_validate(r, from_attributes=True) for r in rows]
