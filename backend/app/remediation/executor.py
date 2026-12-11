"""The remediation executor: the only code that changes the fleet on purpose.

Runs in the worker (the fleet lives in the worker's memory) as the
``execute_remediation`` job, which the API enqueues after an approval. A unit
test checks that nothing else calls the engine's operation methods, and the
agent package cannot import this module at all.

Execution is at-most-once:

* the job is registered with ``max_tries=1`` — a timed-out or crashed run is
  never retried automatically, because a retry could apply an action twice;
* the job claims the row with a compare-and-set (approved → executing), so a
  duplicate job finds nothing to claim;
* a row left ``executing`` by a worker crash is failed on the next start.

Before acting, the executor re-checks the approval against the fleet as it is
*now*: the approval must be fresh, a rollback must still target the version it
was proposed against, and the engine re-validates its own preconditions
(capacity budget, a rollout already running, a cache that is down...). Engine
calls are synchronous, so no tick can interleave with an operation.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from prometheus_client import Counter
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import RemediationAction, RemediationStatus
from app.models import Remediation, Service
from app.remediation import service
from app.simulation.engine import OperationError, OperationResult, SimulationEngine

logger = logging.getLogger("sentinel.remediation")

REMEDIATIONS_EXECUTED = Counter(
    "sentinel_remediations_executed_total",
    "Remediations run by the executor, by outcome",
    ["action", "outcome"],
)


@dataclass(frozen=True)
class Execution:
    status: RemediationStatus
    error: str | None
    result: dict[str, Any] | None


def _apply(
    engine: SimulationEngine,
    action: RemediationAction,
    target: str,
    params: dict[str, Any],
    actor: str,
) -> OperationResult:
    match action:
        case RemediationAction.RESTART_SERVICE:
            return engine.restart_service(target, actor)
        case RemediationAction.SCALE_SERVICE:
            return engine.scale_service(target, int(params["replicas"]), actor)
        case RemediationAction.CLEAR_CACHE:
            return engine.flush_cache(target, actor)
        case RemediationAction.ADJUST_RESOURCES:
            return engine.adjust_resources(target, actor)
        case RemediationAction.ROLLBACK_DEPLOYMENT:
            return engine.rollback_deployment(target, actor)
    raise OperationError(f"unsupported action: {action}")  # pragma: no cover


def _stale_reason(
    rem: Remediation, target: str, engine: SimulationEngine, now: datetime, approval_ttl_s: int
) -> str | None:
    if rem.decided_at is None or now - rem.decided_at > timedelta(seconds=approval_ttl_s):
        return f"approval expired: not executed within {approval_ttl_s}s of approval"
    if rem.action is RemediationAction.ROLLBACK_DEPLOYMENT:
        expected = rem.preconditions.get("version")
        live = engine.version_of(target)
        if expected and live != expected:
            return (
                f"the fleet changed since the proposal: {target} is now at {live}, but the "
                f"rollback was proposed against {expected}"
            )
    return None


async def execute_remediation(
    sessionmaker: async_sessionmaker[AsyncSession],
    engine: SimulationEngine,
    remediation_id: uuid.UUID,
    *,
    approval_ttl_s: int,
) -> Execution | None:
    """Run one approved remediation to a terminal state. None if it wasn't claimable."""
    async with sessionmaker() as s:
        rem = await service.claim(s, remediation_id, datetime.now(UTC))
        if rem is None:
            return None
        target = await s.get(Service, rem.target_service_id)
        assert target is not None
        target_name = target.name
        await s.commit()

    actor = rem.decided_by or service.SYSTEM
    error: str | None = None
    result: dict[str, Any] | None = None
    try:
        error = _stale_reason(rem, target_name, engine, datetime.now(UTC), approval_ttl_s)
        if error is None:
            before = engine.service_state(target_name)
            op = _apply(engine, rem.action, target_name, rem.params, actor)
            result = {
                "effects": op.effects,
                "before": before,
                "after": engine.service_state(target_name),
            }
    except OperationError as exc:
        error = f"precondition failed: {exc}"
    except Exception as exc:  # an engine bug must still end in a terminal state
        logger.exception("remediation_crashed", extra={"ctx": {"remediation": str(rem.id)}})
        error = f"internal error: {type(exc).__name__}: {exc}"

    async with sessionmaker() as s:
        await service.finish(s, rem.id, error=error, result=result, now=datetime.now(UTC))
        if error is None and rem.action is RemediationAction.SCALE_SERVICE:
            await s.execute(
                update(Service)
                .where(Service.id == rem.target_service_id)
                .values(desired_instances=int(rem.params["replicas"]))
            )
        await s.commit()

    outcome = RemediationStatus.FAILED if error else RemediationStatus.SUCCEEDED
    REMEDIATIONS_EXECUTED.labels(rem.action.value, outcome.value).inc()
    logger.info(
        "remediation_executed",
        extra={
            "ctx": {
                "remediation": str(rem.id),
                "action": rem.action.value,
                "service": target_name,
                "actor": actor,
                "outcome": outcome.value,
                "error": error,
            }
        },
    )
    return Execution(outcome, error, result)
