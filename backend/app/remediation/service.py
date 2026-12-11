"""Remediation workflow: propose → decide (human) → claim → finish (executor).

Every status change is a compare-and-set on the current status, and every one
writes a timeline event (for responders) and an audit entry (for the record)
in the same transaction. See ``app/domain/remediations.py`` for the machine.

Where proposals come from
-------------------------
* **The agent's report.** ``sync_from_reports`` turns each recommendation in a
  completed report into a proposal. The agent itself never writes here — its
  package cannot import this one — so a recommendation is only data until this
  module, outside the agent, materialises it. Recommendations that fail the
  catalogue's checks are stored as rejected *by policy*, so the record shows
  what the agent suggested and why it was refused.
* **A human**, through the API (``source = manual``).

A newer report supersedes the agent's still-pending proposals from older ones.
"""

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.report import Remediation as RecommendedRemediation
from app.core.config import Settings
from app.core.errors import AppError, ConflictError, NotFoundError
from app.domain.enums import (
    IncidentEventKind,
    IncidentStatus,
    RemediationAction,
    RemediationStatus,
    RiskLevel,
)
from app.models import Incident, IncidentReportRecord, Remediation, Service
from app.remediation import catalog as actions
from app.repositories import audit
from app.repositories import catalog as service_catalog
from app.repositories import incidents as incident_repo
from app.simulation.topology import FLEET, index_by_name

logger = logging.getLogger("sentinel.remediation")

AGENT = "agent"
POLICY = "policy"
SYSTEM = "system"
SPECS = index_by_name(FLEET)
S = RemediationStatus


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"


class InvalidRemediationRequest(AppError):
    status_code = 422
    code = "invalid_remediation"


def describe(action: RemediationAction, service: str, params: dict[str, Any]) -> str:
    if action is RemediationAction.SCALE_SERVICE and "replicas" in params:
        return f"scale {service} to {params['replicas']} instances"
    return f"{action.value.replace('_', ' ')} on {service}"


async def catalog_state(session: AsyncSession) -> tuple[dict[str, Service], dict[str, int]]:
    services = {s.name: s for s in await service_catalog.list_services(session)}
    return services, {name: s.desired_instances for name, s in services.items()}


async def _service_name(session: AsyncSession, service_id: uuid.UUID) -> str:
    return (
        await session.execute(select(Service.name).where(Service.id == service_id))
    ).scalar_one()


def _record(
    session: AsyncSession,
    rem: Remediation,
    service: str,
    now: datetime,
    actor: str,
    audit_action: str,
    *,
    event: IncidentEventKind | None,
    message: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Timeline event (if any) plus audit entry, in the caller's transaction."""
    data = {
        "remediation_id": str(rem.id),
        "action": rem.action.value,
        "service": service,
        "params": rem.params,
        **(extra or {}),
    }
    if event is not None:
        incident_repo.add_event(session, rem.incident_id, now, event, actor, message[:2000], data)
    audit.record(
        session,
        ts=now,
        actor=actor,
        action=f"remediation.{audit_action}",
        entity="remediation",
        entity_id=rem.id,
        incident_id=rem.incident_id,
        payload={**data, "message": message[:2000]},
    )


# ---- proposals ---------------------------------------------------------------------


async def propose(
    session: AsyncSession,
    incident: Incident,
    *,
    action: RemediationAction,
    target_service: str,
    replicas: int | None,
    rationale: str,
    risk: RiskLevel,
    evidence: Sequence[str] = (),
    source: str,
    proposed_by: str,
    now: datetime,
    report_id: uuid.UUID | None = None,
    report_index: int | None = None,
) -> Remediation:
    """Create a proposal. Raises ``InvalidRemediationError`` if it can't apply at all."""
    services, desired = await catalog_state(session)
    svc, spec = services.get(target_service), SPECS.get(target_service)
    actions.validate(action, spec if svc else None, replicas, SPECS, desired)
    assert svc is not None and spec is not None
    impact, effective_risk = actions.assess(action, spec, replicas, SPECS, desired, risk)
    rem = Remediation(
        incident_id=incident.id,
        target_service_id=svc.id,
        action=action,
        params=actions.params_for(action, replicas),
        status=S.PROPOSED,
        source=source,
        proposed_by=proposed_by,
        rationale=rationale,
        risk=effective_risk,
        evidence=list(evidence),
        report_id=report_id,
        report_index=report_index,
        preconditions={"version": svc.current_version, "instances": svc.desired_instances},
    )
    session.add(rem)
    await session.flush()
    what = describe(action, target_service, rem.params)
    _record(
        session,
        rem,
        target_service,
        now,
        proposed_by,
        "proposed",
        event=IncidentEventKind.REMEDIATION_PROPOSED,
        message=f"Proposed: {what} ({effective_risk.value} risk) — awaiting approval",
        extra={"risk": effective_risk.value, "impact": impact, "source": source},
    )
    return rem


async def _reject_by_policy(
    session: AsyncSession,
    incident: Incident,
    item: RecommendedRemediation,
    reason: str,
    report_id: uuid.UUID,
    index: int,
    now: datetime,
) -> None:
    svc = await service_catalog.get_service(session, item.target_service)
    if svc is None:  # grounding checks make this unreachable; never invent a target
        logger.warning("recommendation_for_unknown_service", extra={"ctx": {"index": index}})
        return
    rem = Remediation(
        incident_id=incident.id,
        target_service_id=svc.id,
        action=item.action,
        params=actions.params_for(item.action, item.replicas),
        status=S.REJECTED,
        source="agent",
        proposed_by=AGENT,
        rationale=item.rationale,
        risk=RiskLevel(item.risk.value),
        evidence=list(item.evidence),
        report_id=report_id,
        report_index=index,
        decided_by=POLICY,
        decided_at=now,
        decision_note=reason,
    )
    session.add(rem)
    await session.flush()
    _record(
        session,
        rem,
        svc.name,
        now,
        POLICY,
        "rejected",
        event=IncidentEventKind.REMEDIATION_REJECTED,
        message=f"Agent recommendation refused by policy: {reason}",
    )


async def sync_from_reports(session: AsyncSession, now: datetime, ttl: timedelta) -> int:
    """Materialise proposals from recent complete reports that have none yet.

    Idempotent: ``(report_id, report_index)`` is unique, and each report is
    handled in its own savepoint, so a concurrent sync just loses the race.
    """
    has_rows = exists().where(Remediation.report_id == IncidentReportRecord.id)
    reports = (
        (
            await session.execute(
                select(IncidentReportRecord)
                .where(
                    IncidentReportRecord.partial.is_(False),
                    IncidentReportRecord.created_at >= now - ttl,
                    ~has_rows,
                )
                .order_by(IncidentReportRecord.created_at)
            )
        )
        .scalars()
        .all()
    )
    created = 0
    for rpt in reports:
        items = rpt.report.get("recommended_remediations") or []
        incident = await session.get(Incident, rpt.incident_id)
        if not items or incident is None or incident.status is IncidentStatus.RESOLVED:
            continue
        try:
            async with session.begin_nested():
                await _supersede(session, incident.id, rpt.id, now)
                for i, raw in enumerate(items):
                    try:
                        item = RecommendedRemediation.model_validate(raw)
                    except ValidationError as exc:
                        logger.warning(
                            "unreadable_recommendation", extra={"ctx": {"error": str(exc)[:300]}}
                        )
                        continue
                    try:
                        await propose(
                            session,
                            incident,
                            action=item.action,
                            target_service=item.target_service,
                            replicas=item.replicas,
                            rationale=item.rationale,
                            risk=RiskLevel(item.risk.value),
                            evidence=item.evidence,
                            source="agent",
                            proposed_by=AGENT,
                            now=now,
                            report_id=rpt.id,
                            report_index=i,
                        )
                        created += 1
                    except actions.InvalidRemediationError as exc:
                        await _reject_by_policy(session, incident, item, str(exc), rpt.id, i, now)
        except IntegrityError:
            continue  # another sync materialised this report first
    return created


async def _supersede(
    session: AsyncSession, incident_id: uuid.UUID, report_id: uuid.UUID, now: datetime
) -> None:
    rows = await session.execute(
        update(Remediation)
        .where(
            Remediation.incident_id == incident_id,
            Remediation.status == S.PROPOSED,
            Remediation.source == "agent",
            Remediation.report_id != report_id,
        )
        .values(
            status=S.EXPIRED,
            decided_by=SYSTEM,
            decided_at=now,
            decision_note="superseded by a newer investigation report",
        )
        .returning(Remediation)
    )
    for rem in rows.scalars().all():
        _record(
            session,
            rem,
            await _service_name(session, rem.target_service_id),
            now,
            SYSTEM,
            "expired",
            event=None,
            message="superseded by a newer investigation report",
        )


# ---- housekeeping ------------------------------------------------------------------


async def expire_stale(session: AsyncSession, now: datetime, ttl: timedelta) -> int:
    """Proposals past their TTL, or on resolved incidents, can no longer be approved."""
    candidates = (
        await session.execute(
            select(Remediation.id, Incident.status)
            .join(Incident, Incident.id == Remediation.incident_id)
            .where(
                Remediation.status == S.PROPOSED,
                or_(Remediation.created_at < now - ttl, Incident.status == IncidentStatus.RESOLVED),
            )
        )
    ).all()
    for rem_id, incident_status in candidates:
        reason = (
            "the incident was resolved"
            if incident_status is IncidentStatus.RESOLVED
            else f"not decided within {int(ttl.total_seconds() // 60)} minutes; evidence is stale"
        )
        await _expire(session, rem_id, reason, now)
    return len(candidates)


async def _expire(session: AsyncSession, rem_id: uuid.UUID, reason: str, now: datetime) -> bool:
    rem = (
        await session.execute(
            update(Remediation)
            .where(Remediation.id == rem_id, Remediation.status == S.PROPOSED)
            .values(status=S.EXPIRED, decided_by=SYSTEM, decided_at=now, decision_note=reason)
            .returning(Remediation)
        )
    ).scalar_one_or_none()
    if rem is None:
        return False
    name = await _service_name(session, rem.target_service_id)
    _record(session, rem, name, now, SYSTEM, "expired", event=None, message=reason)
    return True


async def fail_unexecuted(session: AsyncSession, now: datetime, approval_ttl_s: int) -> int:
    """Approvals the executor never picked up (lost job, worker down) are void."""
    rows = await session.execute(
        update(Remediation)
        .where(
            Remediation.status == S.APPROVED,
            Remediation.decided_at < now - timedelta(seconds=approval_ttl_s),
        )
        .values(
            status=S.FAILED,
            finished_at=now,
            error=f"not executed within {approval_ttl_s}s of approval; approve again if "
            "it is still needed",
        )
        .returning(Remediation)
    )
    failed = rows.scalars().all()
    for rem in failed:
        name = await _service_name(session, rem.target_service_id)
        _record(
            session,
            rem,
            name,
            now,
            SYSTEM,
            "failed",
            event=IncidentEventKind.REMEDIATION_FAILED,
            message=f"Not executed: {rem.error}",
        )
    return len(failed)


async def fail_interrupted(session: AsyncSession, now: datetime) -> int:
    """On worker start: anything still ``executing`` was cut off mid-flight."""
    rows = await session.execute(
        update(Remediation)
        .where(Remediation.status == S.EXECUTING)
        .values(
            status=S.FAILED,
            finished_at=now,
            error="the worker restarted during execution; the simulated fleet was reset",
        )
        .returning(Remediation)
    )
    failed = rows.scalars().all()
    for rem in failed:
        name = await _service_name(session, rem.target_service_id)
        _record(
            session,
            rem,
            name,
            now,
            SYSTEM,
            "failed",
            event=IncidentEventKind.REMEDIATION_FAILED,
            message=f"Execution interrupted: {rem.error}",
        )
    return len(failed)


# ---- human decisions -----------------------------------------------------------------


async def decide(
    session: AsyncSession,
    rem_id: uuid.UUID,
    *,
    approve: bool,
    actor: str,
    note: str | None,
    now: datetime,
    settings: Settings,
) -> Remediation:
    """Approve or reject a proposal. The caller commits (and, on approval, enqueues)."""
    rem = await session.get(Remediation, rem_id)
    if rem is None:
        raise NotFoundError("remediation not found")
    incident = await session.get(Incident, rem.incident_id)
    assert incident is not None
    service = await _service_name(session, rem.target_service_id)
    if rem.status is not S.PROPOSED:
        raise ConflictError(
            f"remediation is {rem.status.value}; only a proposed remediation can be decided"
        )

    if approve:
        ttl = timedelta(minutes=settings.remediation_proposal_ttl_minutes)
        stale = None
        if incident.status is IncidentStatus.RESOLVED:
            stale = "the incident was resolved"
        elif rem.created_at < now - ttl:
            stale = f"proposed more than {int(ttl.total_seconds() // 60)} minutes ago"
        if stale:
            await _expire(session, rem.id, f"{stale}; evidence is stale", now)
            await session.commit()
            raise ConflictError(f"proposal expired: {stale}. Re-investigate before acting.")
        if settings.remediation_four_eyes and rem.source == "manual" and rem.proposed_by == actor:
            raise ForbiddenError("four-eyes rule: you cannot approve a remediation you proposed")
        _, desired = await catalog_state(session)
        try:
            actions.validate(
                rem.action, SPECS.get(service), rem.params.get("replicas"), SPECS, desired
            )
        except actions.InvalidRemediationError as exc:
            raise ConflictError(f"no longer applicable: {exc}") from exc

    target = S.APPROVED if approve else S.REJECTED
    try:
        changed = await session.execute(
            update(Remediation)
            .where(Remediation.id == rem.id, Remediation.status == S.PROPOSED)
            .values(status=target, decided_by=actor, decided_at=now, decision_note=note)
            .returning(Remediation.id)
        )
    except IntegrityError as exc:  # uq_remediations_one_in_flight
        await session.rollback()
        raise ConflictError(
            f"another remediation for {service} is already approved or executing"
        ) from exc
    if changed.first() is None:
        await session.rollback()
        raise ConflictError("remediation was decided by someone else a moment ago")
    await session.refresh(rem)

    what = describe(rem.action, service, rem.params)
    if approve:
        locked = await incident_repo.get_incident(session, str(incident.id), lock=True)
        assert locked is not None
        if locked.status is IncidentStatus.OPEN:  # approving is engagement
            await incident_repo.transition(session, locked, IncidentStatus.ACKNOWLEDGED, actor, now)
        message = f"Approved by {actor}: {what}" + (f" — {note}" if note else "")
        _record(
            session,
            rem,
            service,
            now,
            actor,
            "approved",
            event=IncidentEventKind.REMEDIATION_APPROVED,
            message=message,
        )
    else:
        _record(
            session,
            rem,
            service,
            now,
            actor,
            "rejected",
            event=IncidentEventKind.REMEDIATION_REJECTED,
            message=f"Rejected by {actor}: {what} — {note}",
        )
    return rem


# ---- execution bookkeeping (called by the executor) ------------------------------------


async def claim(session: AsyncSession, rem_id: uuid.UUID, now: datetime) -> Remediation | None:
    """approved → executing. None if it isn't approved (already claimed, failed, unknown)."""
    rem = (
        await session.execute(
            update(Remediation)
            .where(Remediation.id == rem_id, Remediation.status == S.APPROVED)
            .values(status=S.EXECUTING, started_at=now)
            .returning(Remediation)
        )
    ).scalar_one_or_none()
    if rem is None:
        return None
    name = await _service_name(session, rem.target_service_id)
    _record(
        session,
        rem,
        name,
        now,
        rem.decided_by or SYSTEM,
        "execution_started",
        event=None,
        message="execution started",
    )
    return rem


async def finish(
    session: AsyncSession,
    rem_id: uuid.UUID,
    *,
    error: str | None,
    result: dict[str, Any] | None,
    now: datetime,
) -> Remediation:
    status = S.FAILED if error else S.SUCCEEDED
    rem = (
        await session.execute(
            update(Remediation)
            .where(Remediation.id == rem_id, Remediation.status == S.EXECUTING)
            .values(status=status, finished_at=now, result=result, error=error)
            .returning(Remediation)
        )
    ).scalar_one()
    name = await _service_name(session, rem.target_service_id)
    what = describe(rem.action, name, rem.params)
    if error:
        message = f"Remediation failed: {what} — {error}"
        kind = IncidentEventKind.REMEDIATION_FAILED
    else:
        effects = "; ".join((result or {}).get("effects", []))
        message = f"Remediation executed: {what}" + (f" ({effects})" if effects else "")
        kind = IncidentEventKind.REMEDIATION_SUCCEEDED
    _record(
        session,
        rem,
        name,
        now,
        rem.decided_by or SYSTEM,
        "succeeded" if not error else "failed",
        event=kind,
        message=message,
        extra={"result": result, "error": error},
    )
    return rem


# ---- reads ---------------------------------------------------------------------------


async def list_remediations(
    session: AsyncSession,
    *,
    incident_id: uuid.UUID | None = None,
    statuses: Sequence[RemediationStatus] | None = None,
    limit: int = 100,
) -> list[tuple[Remediation, str, int]]:
    stmt = (
        select(Remediation, Service.name, Incident.number)
        .join(Service, Service.id == Remediation.target_service_id)
        .join(Incident, Incident.id == Remediation.incident_id)
    )
    conds = []
    if incident_id:
        conds.append(Remediation.incident_id == incident_id)
    if statuses:
        conds.append(Remediation.status.in_(statuses))
    if conds:
        stmt = stmt.where(and_(*conds))
    stmt = stmt.order_by(Remediation.created_at.desc()).limit(limit)
    return [(r, name, num) for r, name, num in (await session.execute(stmt)).all()]


async def get_remediation(
    session: AsyncSession, rem_id: uuid.UUID
) -> tuple[Remediation, str, int] | None:
    row = (
        await session.execute(
            select(Remediation, Service.name, Incident.number)
            .join(Service, Service.id == Remediation.target_service_id)
            .join(Incident, Incident.id == Remediation.incident_id)
            .where(Remediation.id == rem_id)
        )
    ).first()
    return (row[0], row[1], row[2]) if row else None
