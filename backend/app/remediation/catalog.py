"""The action catalogue: what each remediation does, where it applies, what it costs.

Pure functions over the topology. The API uses them to reject impossible
proposals synchronously (422) and to show responders the impact of an action
*before* they approve it. The executor runs the engine's own checks again at
execution time against the live fleet; this module only sees the catalog.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from app.domain.enums import RemediationAction as A
from app.domain.enums import RiskLevel, ServiceKind
from app.simulation.engine import (
    CACHE_WARMUP_SECONDS,
    MAX_REPLICAS,
    RESTART_SECONDS,
)
from app.simulation.topology import ServiceSpec, db_connection_capacity

_RISK_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


@dataclass(frozen=True)
class ActionSpec:
    action: A
    title: str
    description: str
    kinds: frozenset[ServiceKind]
    min_risk: RiskLevel
    needs_replicas: bool = False


CATALOG: dict[A, ActionSpec] = {
    s.action: s
    for s in (
        ActionSpec(
            A.RESTART_SERVICE,
            "Restart service",
            "Rolling restart, one instance at a time. Frees leaked memory and connections "
            "and clears runaway CPU; does not fix a bug that keeps leaking.",
            frozenset({ServiceKind.API, ServiceKind.DATABASE, ServiceKind.CACHE}),
            RiskLevel.LOW,
        ),
        ActionSpec(
            A.SCALE_SERVICE,
            "Scale service",
            "Set the instance count. New instances take ~30 s to become ready. Bounded by "
            "the database connection budget.",
            frozenset({ServiceKind.API}),
            RiskLevel.LOW,
            needs_replicas=True,
        ),
        ActionSpec(
            A.CLEAR_CACHE,
            "Flush cache",
            "Empty the cache to end an eviction storm. The cache then warms up again, "
            "sending extra reads to the database for about a minute.",
            frozenset({ServiceKind.CACHE}),
            RiskLevel.MEDIUM,
        ),
        ActionSpec(
            A.ADJUST_RESOURCES,
            "Raise resource limits",
            "Raise CPU and memory limits by 50% (at most twice). Applied by a rolling "
            "restart; the new limits take effect when it completes.",
            frozenset({ServiceKind.API, ServiceKind.DATABASE}),
            RiskLevel.LOW,
        ),
        ActionSpec(
            A.ROLLBACK_DEPLOYMENT,
            "Roll back deployment",
            "Return the service to its previous version. Refused if the service has been "
            "deployed again since the proposal was made.",
            frozenset({ServiceKind.API}),
            RiskLevel.MEDIUM,
        ),
    )
}


class InvalidRemediationError(ValueError):
    pass


def validate(
    action: A,
    spec: ServiceSpec | None,
    replicas: int | None,
    specs: Mapping[str, ServiceSpec],
    desired: Mapping[str, int],
) -> None:
    """Can this action be applied to this service at all, given the current catalog?"""
    if spec is None:
        raise InvalidRemediationError("unknown service")
    entry = CATALOG[action]
    if spec.kind not in entry.kinds:
        kinds = ", ".join(sorted(k.value for k in entry.kinds))
        raise InvalidRemediationError(
            f"{action.value} does not apply to {spec.name} (a {spec.kind.value} service; "
            f"applies to: {kinds})"
        )
    if not entry.needs_replicas:
        if replicas is not None:
            raise InvalidRemediationError("replicas only applies to scale_service")
        return
    if replicas is None:
        raise InvalidRemediationError("scale_service requires replicas")
    if not 1 <= replicas <= MAX_REPLICAS:
        raise InvalidRemediationError(f"replicas must be between 1 and {MAX_REPLICAS}")
    current = desired.get(spec.name, spec.instances)
    if replicas == current:
        raise InvalidRemediationError(f"{spec.name} already runs {replicas} instance(s)")
    db = next((s for s in specs.values() if s.max_connections), None)
    if db and db.max_connections and spec.uses_db_pool:
        needed = db_connection_capacity(specs, {**desired, spec.name: replicas})
        if needed > db.max_connections:
            raise InvalidRemediationError(
                f"{replicas} instances of {spec.name} would let connection pools open "
                f"{needed} connections; {db.name} allows {db.max_connections}"
            )


def params_for(action: A, replicas: int | None) -> dict[str, int]:
    return {"replicas": replicas} if CATALOG[action].needs_replicas and replicas else {}


def _restart_impact(spec: ServiceSpec, n: int) -> list[str]:
    if n <= 1:
        return [f"single instance: {spec.name} is unavailable for ~{RESTART_SECONDS}s"]
    return [
        f"rolling restart of {n} instances, one at a time (~{RESTART_SECONDS * n}s); "
        f"capacity is {n - 1}/{n} while each restarts"
    ]


def assess(
    action: A,
    spec: ServiceSpec,
    replicas: int | None,
    specs: Mapping[str, ServiceSpec],
    desired: Mapping[str, int],
    proposed_risk: RiskLevel,
) -> tuple[list[str], RiskLevel]:
    """Expected impact, in words, and the effective risk.

    The effective risk is never lower than the catalogue's floor for the action,
    nor than what the situation implies (taking down a single-instance service is
    high risk whatever the proposer thought).
    """
    n = desired.get(spec.name, spec.instances)
    floor = CATALOG[action].min_risk
    impact: list[str]
    if action is A.RESTART_SERVICE:
        impact = _restart_impact(spec, n)
        if n <= 1:
            floor = RiskLevel.HIGH
    elif action is A.ADJUST_RESOURCES:
        impact = ["CPU and memory limits x1.5", *_restart_impact(spec, n)]
        if n <= 1:
            floor = RiskLevel.HIGH
    elif action is A.SCALE_SERVICE and replicas is not None:
        if replicas > n:
            impact = [f"{n} -> {replicas} instances; new ones ready in ~{RESTART_SECONDS}s"]
        else:
            impact = [f"{n} -> {replicas} instances: capacity drops to {replicas}/{n}"]
            floor = RiskLevel.MEDIUM
        db = next((s for s in specs.values() if s.max_connections), None)
        if db and spec.uses_db_pool:
            needed = db_connection_capacity(specs, {**desired, spec.name: replicas})
            impact.append(f"database connection capacity {needed}/{db.max_connections}")
    elif action is A.CLEAR_CACHE:
        impact = [
            f"hit rate halves, then recovers over ~{CACHE_WARMUP_SECONDS}s; "
            "callers read from the database meanwhile"
        ]
    else:  # rollback
        impact = ["returns the service to its previous version (records a rollback deployment)"]
    risk = max(proposed_risk, floor, key=_RISK_ORDER.__getitem__)
    return impact, risk
