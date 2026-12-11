"""Remediation building blocks that need no database: the state machine, the
action catalogue, the simulator operations, and the execution boundary."""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import RemediationAction as A
from app.domain.enums import RemediationStatus as S
from app.domain.enums import RiskLevel
from app.domain.remediations import (
    IN_FLIGHT,
    TERMINAL,
    InvalidRemediationTransition,
    check_transition,
)
from app.remediation import catalog
from app.simulation.engine import MAX_RESOURCE_FACTOR, OperationError, SimulationEngine
from app.simulation.faults import FaultType
from app.simulation.topology import FLEET, db_connection_capacity, index_by_name

SPECS = index_by_name(FLEET)
DESIRED = {s.name: s.instances for s in FLEET}
T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)

# --------------------------------------------------------------------------- state machine


def test_happy_path_and_terminal_states() -> None:
    for a, b in [(S.PROPOSED, S.APPROVED), (S.APPROVED, S.EXECUTING), (S.EXECUTING, S.SUCCEEDED)]:
        check_transition(a, b)
    assert {S.REJECTED, S.EXPIRED, S.SUCCEEDED, S.FAILED} == TERMINAL
    assert {S.APPROVED, S.EXECUTING} == IN_FLIGHT


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (S.PROPOSED, S.EXECUTING),  # nothing runs without an approval
        (S.PROPOSED, S.SUCCEEDED),
        (S.REJECTED, S.APPROVED),  # a rejection is final
        (S.EXPIRED, S.APPROVED),
        (S.SUCCEEDED, S.EXECUTING),  # never twice
        (S.FAILED, S.EXECUTING),  # a failed action is re-proposed, not retried
        (S.APPROVED, S.REJECTED),
    ],
)
def test_forbidden_transitions(current: S, target: S) -> None:
    with pytest.raises(InvalidRemediationTransition):
        check_transition(current, target)


# --------------------------------------------------------------------------- catalogue


def test_every_action_is_catalogued() -> None:
    assert set(catalog.CATALOG) == set(A)


@pytest.mark.parametrize(
    ("action", "service", "replicas", "error"),
    [
        (A.CLEAR_CACHE, "orders-service", None, "does not apply to orders-service"),
        (A.SCALE_SERVICE, "postgres-primary", 2, "does not apply"),
        (A.ROLLBACK_DEPLOYMENT, "redis-cache", None, "does not apply"),
        (A.SCALE_SERVICE, "orders-service", None, "requires replicas"),
        (A.RESTART_SERVICE, "orders-service", 4, "replicas only applies"),
        (A.SCALE_SERVICE, "orders-service", 3, "already runs 3"),
        (A.SCALE_SERVICE, "orders-service", 21, "between 1 and 20"),
        (A.SCALE_SERVICE, "orders-service", 12, "postgres-primary allows 300"),
    ],
)
def test_invalid_proposals_are_refused(
    action: A, service: str, replicas: int | None, error: str
) -> None:
    with pytest.raises(catalog.InvalidRemediationError, match=error):
        catalog.validate(action, SPECS[service], replicas, SPECS, DESIRED)


def test_connection_budget_counts_every_pool() -> None:
    # auth 3x10 + orders 3x20 + inventory 2x15 + payments 2x10 + 5 reserved
    assert db_connection_capacity(SPECS, DESIRED) == 145
    assert db_connection_capacity(SPECS, {**DESIRED, "orders-service": 10}) == 285
    catalog.validate(A.SCALE_SERVICE, SPECS["orders-service"], 10, SPECS, DESIRED)  # fits


def test_risk_never_drops_below_what_the_situation_implies() -> None:
    impact, risk = catalog.assess(
        A.RESTART_SERVICE, SPECS["postgres-primary"], None, SPECS, DESIRED, RiskLevel.LOW
    )
    assert risk is RiskLevel.HIGH and "unavailable" in impact[0]
    impact, risk = catalog.assess(
        A.RESTART_SERVICE, SPECS["orders-service"], None, SPECS, DESIRED, RiskLevel.LOW
    )
    assert risk is RiskLevel.LOW and "capacity is 2/3" in impact[0]
    _, risk = catalog.assess(
        A.CLEAR_CACHE, SPECS["redis-cache"], None, SPECS, DESIRED, RiskLevel.LOW
    )
    assert risk is RiskLevel.MEDIUM  # the catalogue's floor
    impact, risk = catalog.assess(
        A.SCALE_SERVICE, SPECS["orders-service"], 5, SPECS, DESIRED, RiskLevel.HIGH
    )
    assert risk is RiskLevel.HIGH  # the proposer's own assessment is kept if higher
    assert impact == [
        "3 -> 5 instances; new ones ready in ~30s",
        "database connection capacity 185/300",
    ]


# --------------------------------------------------------------------------- operations


class Fleet:
    def __init__(self, seed: int = 11) -> None:
        self.engine = SimulationEngine(seed=seed)
        self.t = T0

    def run(self, ticks: int, service: str) -> list[dict[str, Any]]:
        out = []
        for _ in range(ticks):
            result = self.engine.tick(self.t)
            self.t += timedelta(seconds=5)
            sample = next(s for s in result.samples if s.service == service)
            out.append(sample.__dict__ | {"logs": [r for r in result.logs]})
        return out

    def inject(self, fault: FaultType, service: str, intensity: float = 0.8) -> None:
        self.engine.inject_fault(fault, service, self.t, intensity, 3600)


@pytest.fixture
def fleet() -> Fleet:
    f = Fleet()
    f.run(20, "orders-service")
    return f


def test_rollback_undoes_a_bad_deploy(fleet: Fleet) -> None:
    fleet.inject(FaultType.LATENCY_REGRESSION, "orders-service")
    bad = fleet.engine.version_of("orders-service")
    regressed = fleet.run(12, "orders-service")[-1]["latency_p95_ms"]

    op = fleet.engine.rollback_deployment("orders-service", "alice")
    assert "latency_regression cleared" in op.effects
    assert fleet.engine.version_of("orders-service") != bad
    assert fleet.engine.active_faults == []
    ticks = fleet.run(12, "orders-service")
    deploy_logs = [r for t in ticks for r in t["logs"] if "Rollback completed" in r.message]
    assert deploy_logs and "(by alice)" in deploy_logs[0].message
    assert ticks[-1]["latency_p95_ms"] < regressed * 0.75
    with pytest.raises(OperationError, match="no earlier version"):
        fleet.engine.rollback_deployment("orders-service", "alice")  # nothing left to undo


def test_rolling_restart_keeps_capacity_and_frees_leaked_connections(fleet: Fleet) -> None:
    fleet.inject(FaultType.DB_CONNECTION_LEAK, "orders-service")
    leaking = fleet.run(40, "orders-service")[-1]
    assert leaking["db_conn_active"] == leaking["db_conn_max"]  # pool exhausted

    fleet.engine.restart_service("orders-service", "alice")
    with pytest.raises(OperationError, match="already in progress"):
        fleet.engine.restart_service("orders-service", "bob")
    during = fleet.run(20, "orders-service")  # 3 instances x 30 s, plus a tick to start
    assert min(t["instances_healthy"] for t in during) == 2  # never more than one down
    state = fleet.engine.service_state("orders-service")
    assert state["rollout_in_progress"] is False
    assert during[-1]["error_rate"] < leaking["error_rate"] / 4
    # The fault (the bug) is still there: a restart buys time, it doesn't fix code.
    assert state["active_faults"] == ["db_connection_leak"]


def test_restart_of_a_downed_service_brings_every_instance_back(fleet: Fleet) -> None:
    fleet.inject(FaultType.SERVICE_OUTAGE, "inventory-service")
    assert fleet.run(2, "inventory-service")[-1]["instances_healthy"] == 0
    op = fleet.engine.restart_service("inventory-service", "alice")
    assert "service_outage cleared" in op.effects[0]
    ticks = fleet.run(8, "inventory-service")
    assert ticks[0]["instances_healthy"] == 0 and ticks[-1]["instances_healthy"] == 2


def test_restart_clears_runaway_cpu_when_the_rollout_completes(fleet: Fleet) -> None:
    fleet.inject(FaultType.CPU_SPIKE, "payments-service")
    hot = fleet.run(6, "payments-service")[-1]["cpu_pct"]
    fleet.engine.restart_service("payments-service", "alice")
    fleet.run(16, "payments-service")
    assert fleet.engine.active_faults == []
    assert fleet.run(6, "payments-service")[-1]["cpu_pct"] < hot - 20


def test_flushing_the_cache_ends_an_eviction_storm_then_warms_up(fleet: Fleet) -> None:
    fleet.inject(FaultType.CACHE_DEGRADATION, "redis-cache")
    degraded = fleet.run(4, "redis-cache")[-1]["cache_hit_rate"]
    fleet.engine.flush_cache("redis-cache", "alice")
    rates = [t["cache_hit_rate"] for t in fleet.run(14, "redis-cache")]
    assert fleet.engine.active_faults == []
    assert degraded < rates[0] < rates[5] < rates[-1] == pytest.approx(0.95)
    with pytest.raises(OperationError, match="needs cache"):
        fleet.engine.flush_cache("orders-service", "alice")


def test_scaling_adds_capacity_after_startup_and_respects_the_budget(fleet: Fleet) -> None:
    before = fleet.run(1, "inventory-service")[-1]
    fleet.engine.scale_service("inventory-service", 4, "alice")
    ticks = fleet.run(8, "inventory-service")
    assert ticks[0]["instances_total"] == 4 and ticks[0]["instances_healthy"] == 2  # starting
    assert ticks[-1]["instances_healthy"] == 4
    assert ticks[-1]["cpu_pct"] < before["cpu_pct"] - 10
    with pytest.raises(OperationError, match="allows 300"):
        fleet.engine.scale_service("orders-service", 12, "alice")
    fleet.engine.scale_service("inventory-service", 1, "alice")
    assert fleet.run(1, "inventory-service")[-1]["instances_total"] == 1


def test_resource_limits_apply_after_the_rollout_and_are_capped(fleet: Fleet) -> None:
    before = fleet.run(1, "auth-service")[-1]["memory_pct"]
    fleet.engine.adjust_resources("auth-service", "alice")
    assert fleet.engine.service_state("auth-service")["resource_factor"] == 1.0  # not yet
    fleet.run(20, "auth-service")
    assert fleet.engine.service_state("auth-service")["resource_factor"] == 1.5
    assert fleet.run(1, "auth-service")[-1]["memory_pct"] < before * 0.8
    fleet.engine.adjust_resources("auth-service", "alice")
    fleet.run(20, "auth-service")
    assert fleet.engine.service_state("auth-service")["resource_factor"] == MAX_RESOURCE_FACTOR
    with pytest.raises(OperationError, match="maximum"):
        fleet.engine.adjust_resources("auth-service", "alice")


def test_operations_do_not_disturb_reproducibility() -> None:
    """Operations consume no randomness: two identical runs stay identical."""

    def run() -> list[float]:
        f = Fleet(seed=5)
        f.run(10, "orders-service")
        f.engine.scale_service("orders-service", 4, "x")
        return [t["latency_p95_ms"] for t in f.run(20, "orders-service")]

    assert run() == run()


# --------------------------------------------------------------------------- boundary

APP = Path(__file__).resolve().parents[2] / "app"
OPERATIONS = {
    "restart_service",
    "scale_service",
    "flush_cache",
    "adjust_resources",
    "rollback_deployment",
}


def test_only_the_executor_calls_fleet_operations() -> None:
    """The executor is the single path from an approval to a change in the fleet."""
    callers = set()
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in OPERATIONS
            ):
                callers.add(str(path.relative_to(APP)))
    # engine.py: adjust_resources reuses restart_service internally.
    assert callers == {"remediation/executor.py", "simulation/engine.py"}
