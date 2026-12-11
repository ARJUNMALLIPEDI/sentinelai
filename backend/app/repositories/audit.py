"""The audit log: who did what to which entity, and when. Append-only.

Writes join the caller's transaction, so an audit entry exists exactly when
the change it describes was committed — never one without the other.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLogEntry


def record(
    session: AsyncSession,
    *,
    ts: datetime,
    actor: str,
    action: str,
    entity: str,
    entity_id: str | uuid.UUID,
    incident_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLogEntry(
            ts=ts,
            actor=actor,
            action=action,
            entity=entity,
            entity_id=str(entity_id),
            incident_id=incident_id,
            payload=payload or {},
        )
    )


async def entries(
    session: AsyncSession,
    *,
    entity: str | None = None,
    entity_id: str | None = None,
    incident_id: uuid.UUID | None = None,
    actor: str | None = None,
    limit: int = 100,
) -> list[AuditLogEntry]:
    stmt = select(AuditLogEntry)
    if entity:
        stmt = stmt.where(AuditLogEntry.entity == entity)
    if entity_id:
        stmt = stmt.where(AuditLogEntry.entity_id == entity_id)
    if incident_id:
        stmt = stmt.where(AuditLogEntry.incident_id == incident_id)
    if actor:
        stmt = stmt.where(AuditLogEntry.actor == actor)
    stmt = stmt.order_by(AuditLogEntry.ts.desc(), AuditLogEntry.id.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars())
