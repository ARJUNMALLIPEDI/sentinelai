"""Remediation end to end against real Postgres and Redis: proposals from reports,
authenticated approval, the executor job acting on the live simulated fleet,
expiry, concurrency guarantees and the append-only audit log."""

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.domain.enums import (
    DeploymentKind,
    InvestigationStatus,
    RemediationStatus,
)
from app.models import (
    Deployment,
    Incident,
    IncidentEvent,
    IncidentReportRecord,
    Investigation,
    Remediation,
    Service,
)
from app.remediation import service as remediation
from app.worker import jobs
from app.worker.detection import run_detection
from app.worker.jobs import WorkerState, run_tick, utcnow
from tests.conftest import make_settings
from tests.integration.test_agent import report_input

pytestmark = pytest.mark.integration

TOKENS = {"alice": "alice-token-0123456789", "bob": "bob-token-0123456789"}
ALICE = {"Authorization": f"Bearer {TOKENS['alice']}"}
BOB = {"Authorization": f"Bearer {TOKENS['bob']}"}
V1 = "/api/v1"


# --------------------------------------------------------------------------- helpers


async def advance(worker: WorkerState, ticks: int) -> None:
    start = worker.last_tick or utcnow()
    for i in range(1, ticks + 1):
        await run_tick(worker, start + timedelta(seconds=5 * i))
        async with worker.sessionmaker() as s, s.begin():
            await run_detection(s, worker.settings.sim_tick_seconds)


async def store_report(
    worker: WorkerState, incident: Incident, recommendations: list[dict[str, Any]]
) -> uuid.UUID:
    """Persist a completed report as an investigation would."""
    now = datetime.now(UTC)
    async with worker.sessionmaker() as s:
        inv = Investigation(
            incident_id=incident.id,
            status=InvestigationStatus.COMPLETED,
            trigger="manual",
            requested_by="test",
            model="claude-sonnet-5-5",
            effort="medium",
        )
        s.add(inv)
        await s.flush()
        rec = IncidentReportRecord(
            incident_id=incident.id,
            investigation_id=inv.id,
            partial=False,
            report=report_input(["E1"], recommended_remediations=recommendations),
            created_at=now,
            root_cause_status="confirmed",
            confidence="high",
        )
        s.add(rec)
        await s.commit()
        return rec.id


def rec(action: str, target: str, **extra: Any) -> dict[str, Any]:
    return {
        "action": action,
        "target_service": target,
        "rationale": f"{action} {target}",
        "risk": "low",
        "evidence": ["E1"],
        **extra,
    }


async def remediations(worker: WorkerState) -> list[Remediation]:
    async with worker.sessionmaker() as s:
        return list(
            (await s.execute(select(Remediation).order_by(Remediation.report_index))).scalars()
        )


async def execute(worker: WorkerState, rem_id: str) -> dict[str, Any]:
    return await jobs.execute_remediation({"state": worker}, rem_id)


async def housekeeping(worker: WorkerState) -> dict[str, int]:
    return await jobs.remediation_housekeeping({"state": worker})


async def backdate(worker: WorkerState, rem_id: str, **cols: timedelta) -> None:
    async with worker.sessionmaker() as s:
        await s.execute(
            update(Remediation)
            .where(Remediation.id == uuid.UUID(rem_id))
            .values({k: datetime.now(UTC) - v for k, v in cols.items()})
        )
        await s.commit()


@pytest.fixture
async def incident(worker: WorkerState) -> Incident:
    """inventory-service outage, opened by real detection."""
    await jobs.inject_fault(
        {"state": worker}, "flt_o", "service_outage", "inventory-service", 1.0, 3600
    )
    await advance(worker, 3)
    async with worker.sessionmaker() as s:
        return (await s.execute(select(Incident))).scalar_one()


def approver_settings(**overrides: Any) -> Settings:
    return make_settings(operator_tokens=TOKENS, sim_seed=7, **overrides)


@pytest.fixture
async def api(
    worker: WorkerState, client_factory: Callable[..., Any]
) -> AsyncIterator[AsyncClient]:
    async with client_factory(approver_settings()) as c:
        yield c


# --------------------------------------------------------------------------- proposals


async def test_report_recommendations_become_proposals_once(
    worker: WorkerState, incident: Incident
) -> None:
    await store_report(
        worker,
        incident,
        [
            rec("restart_service", "inventory-service"),
            rec("clear_cache", "orders-service"),  # wrong kind of service
            rec("scale_service", "inventory-service", replicas=4),
        ],
    )
    assert (await housekeeping(worker))["proposed"] == 2
    rows = await remediations(worker)
    assert [(r.action.value, r.status) for r in rows] == [
        ("restart_service", RemediationStatus.PROPOSED),
        ("clear_cache", RemediationStatus.REJECTED),
        ("scale_service", RemediationStatus.PROPOSED),
    ]
    assert rows[1].decided_by == "policy" and "does not apply" in (rows[1].decision_note or "")
    assert rows[0].proposed_by == "agent" and rows[0].evidence == ["E1"]
    assert rows[0].preconditions["instances"] == 2
    assert rows[2].params == {"replicas": 4}

    assert (await housekeeping(worker))["proposed"] == 0  # idempotent
    assert len(await remediations(worker)) == 3

    # A newer report supersedes the agent's still-pending proposals.
    await store_report(worker, incident, [rec("restart_service", "inventory-service")])
    await housekeeping(worker)
    statuses = [r.status for r in await remediations(worker)]
    assert statuses.count(RemediationStatus.EXPIRED) == 2
    assert statuses.count(RemediationStatus.PROPOSED) == 1

    async with worker.sessionmaker() as s:
        kinds = [e.kind.value for e in (await s.execute(select(IncidentEvent))).scalars()]
    assert kinds.count("remediation_proposed") == 3 and kinds.count("remediation_rejected") == 1


# --------------------------------------------------------------------------- approve + execute


async def test_approve_execute_and_audit(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    await store_report(worker, incident, [rec("restart_service", "inventory-service")])
    await housekeeping(worker)
    [proposal] = (await api.get(f"{V1}/incidents/INC-1/remediations")).json()
    assert proposal["status"] == "proposed"
    assert proposal["impact"] == [
        "rolling restart of 2 instances, one at a time (~60s); capacity is 1/2 while each restarts"
    ]
    rid = proposal["id"]
    approve = f"{V1}/remediations/{rid}/approve"

    r = await api.post(approve)
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"
    r = await api.post(approve, headers={"Authorization": "Bearer not-a-real-token-at-all"})
    assert r.status_code == 401
    r = await api.post(approve, headers=ALICE, json={"note": "inventory is down, go"})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "approved" and body["decided_by"] == "alice"
    assert f"rem-{rid}" in await worker.redis.zrange("arq:queue", 0, -1)
    assert (await api.post(approve, headers=BOB)).status_code == 409  # exactly once
    inc = (await api.get(f"{V1}/incidents/INC-1")).json()
    assert inc["status"] == "acknowledged"  # approving engages the incident

    out = await execute(worker, rid)
    assert out == {"ok": True, "status": "succeeded", "error": None}
    assert (await execute(worker, rid))["ok"] is False  # a second run claims nothing
    done = (await api.get(f"{V1}/remediations/{rid}")).json()
    assert done["status"] == "succeeded" and done["impact"] == []
    assert done["result"]["before"]["instances_healthy"] == 0
    assert "service_outage cleared" in done["result"]["effects"][0]
    assert worker.engine.active_faults == []
    await advance(worker, 8)
    assert worker.engine.service_state("inventory-service")["instances_healthy"] == 2

    timeline = [e["kind"] for e in (await api.get(f"{V1}/incidents/INC-1")).json()["timeline"]]
    assert {"remediation_proposed", "remediation_approved", "remediation_succeeded"} <= set(
        timeline
    )
    audit = (await api.get(f"{V1}/audit", params={"entity_id": rid})).json()
    assert [(a["action"], a["actor"]) for a in reversed(audit)] == [
        ("remediation.proposed", "agent"),
        ("remediation.approved", "alice"),
        ("remediation.execution_started", "alice"),
        ("remediation.succeeded", "alice"),
    ]
    assert len((await api.get(f"{V1}/audit", params={"incident": "INC-1"})).json()) == 4


async def test_rollback_records_the_approver_and_refuses_a_moved_fleet(
    api: AsyncClient, worker: WorkerState
) -> None:
    ctx = {"state": worker}
    await jobs.inject_fault(ctx, "flt_bad", "latency_regression", "orders-service", 1.0, None)
    await advance(worker, 6)
    async with worker.sessionmaker() as s:
        inc = (await s.execute(select(Incident))).scalar_one()

    async def propose_rollback() -> str:
        r = await api.post(
            f"{V1}/incidents/{inc.ref}/remediations",
            headers=BOB,
            json={
                "action": "rollback_deployment",
                "target_service": "orders-service",
                "rationale": "latency jumped right after the deploy",
            },
        )
        assert r.status_code == 201, r.text
        assert r.json()["proposed_by"] == "bob" and r.json()["source"] == "manual"
        return str(r.json()["id"])

    # 1) The fleet moves on between approval and execution: refused.
    first = await propose_rollback()
    assert (await api.post(f"{V1}/remediations/{first}/approve", headers=ALICE)).status_code == 202
    await jobs.clear_fault(ctx, "flt_bad", "someone-else")  # an out-of-band rollback
    out = await execute(worker, first)
    assert out["ok"] is False and "the fleet changed since the proposal" in out["error"]

    # 2) A fresh proposal against the current state is executed and attributed.
    await jobs.inject_fault(ctx, "flt_bad2", "latency_regression", "orders-service", 1.0, None)
    await advance(worker, 2)
    second = await propose_rollback()
    assert (await api.post(f"{V1}/remediations/{second}/approve", headers=ALICE)).status_code == 202
    assert (await execute(worker, second))["ok"] is True
    await advance(worker, 1)
    async with worker.sessionmaker() as s:
        last = (
            await s.execute(select(Deployment).order_by(Deployment.deployed_at.desc()).limit(1))
        ).scalar_one()
        svc = (
            await s.execute(select(Service).where(Service.name == "orders-service"))
        ).scalar_one()
    assert last.kind is DeploymentKind.ROLLBACK and last.initiated_by == "alice"
    assert svc.current_version == last.version == worker.engine.version_of("orders-service")


async def test_reject_manual_proposals_and_four_eyes(
    api: AsyncClient, worker: WorkerState, incident: Incident, client_factory: Callable[..., Any]
) -> None:
    bad = await api.post(
        f"{V1}/incidents/INC-1/remediations",
        headers=BOB,
        json={"action": "clear_cache", "target_service": "orders-service", "rationale": "x"},
    )
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_remediation"
    over = await api.post(
        f"{V1}/incidents/INC-1/remediations",
        headers=BOB,
        json={
            "action": "scale_service",
            "target_service": "orders-service",
            "replicas": 12,
            "rationale": "more",
        },
    )
    assert over.status_code == 422 and "allows 300" in over.json()["error"]["message"]

    r = await api.post(
        f"{V1}/incidents/INC-1/remediations",
        headers=BOB,
        json={
            "action": "scale_service",
            "target_service": "inventory-service",
            "replicas": 4,
            "rationale": "headroom",
            "risk": "low",
        },
    )
    rid = r.json()["id"]
    rej = await api.post(f"{V1}/remediations/{rid}/reject", headers=ALICE, json={"reason": "no"})
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"
    assert (await api.post(f"{V1}/remediations/{rid}/approve", headers=ALICE)).status_code == 409

    async with client_factory(approver_settings(remediation_four_eyes=True)) as strict:
        r = await strict.post(
            f"{V1}/incidents/INC-1/remediations",
            headers=BOB,
            json={"action": "restart_service", "target_service": "auth-service", "rationale": "x"},
        )
        rid = r.json()["id"]
        own = await strict.post(f"{V1}/remediations/{rid}/approve", headers=BOB)
        assert own.status_code == 403 and own.json()["error"]["code"] == "forbidden"
        assert (
            await strict.post(f"{V1}/remediations/{rid}/approve", headers=ALICE)
        ).status_code == 202


async def test_scaling_updates_the_catalog_and_the_budget(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    async def propose(service: str, replicas: int) -> Any:
        return await api.post(
            f"{V1}/incidents/INC-1/remediations",
            headers=BOB,
            json={
                "action": "scale_service",
                "target_service": service,
                "replicas": replicas,
                "rationale": "load",
            },
        )

    # Inventory at 6 would fit today: 145 + 4x15 = 205 of 300 connections.
    assert (await propose("inventory-service", 6)).status_code == 201
    rid = (await propose("orders-service", 8)).json()["id"]
    await api.post(f"{V1}/remediations/{rid}/approve", headers=ALICE)
    assert (await execute(worker, rid))["ok"] is True
    detail = (await api.get(f"{V1}/services/orders-service")).json()
    assert detail["desired_instances"] == 8
    # With orders at 8 (245 connections), the same inventory scale-up no longer fits.
    r = await propose("inventory-service", 6)
    assert r.status_code == 422 and "305 connections" in r.json()["error"]["message"]


async def test_one_action_in_flight_per_service(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    await store_report(
        worker,
        incident,
        [
            rec("restart_service", "inventory-service"),
            rec("scale_service", "inventory-service", replicas=3),
        ],
    )
    await housekeeping(worker)
    first, second = [str(r.id) for r in await remediations(worker)]
    assert (await api.post(f"{V1}/remediations/{first}/approve", headers=ALICE)).status_code == 202
    r = await api.post(f"{V1}/remediations/{second}/approve", headers=BOB)
    assert r.status_code == 409 and "already approved or executing" in r.json()["error"]["message"]
    await execute(worker, first)  # done: the service is free again
    assert (await api.post(f"{V1}/remediations/{second}/approve", headers=BOB)).status_code == 202


async def test_without_operator_tokens_approval_is_disabled(
    worker: WorkerState, incident: Incident, client_factory: Callable[..., Any]
) -> None:
    await store_report(worker, incident, [rec("restart_service", "inventory-service")])
    await housekeeping(worker)
    [rem] = await remediations(worker)
    async with client_factory(make_settings()) as c:
        r = await c.post(f"{V1}/remediations/{rem.id}/approve", headers=ALICE)
        assert r.status_code == 503 and r.json()["error"]["code"] == "approvals_not_configured"
        assert (await c.get(f"{V1}/remediations", params={"status": "proposed"})).status_code == 200


# --------------------------------------------------------------------------- expiry + failure


async def test_stale_proposals_and_approvals_never_run(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    await store_report(
        worker,
        incident,
        [rec("restart_service", "inventory-service"), rec("restart_service", "orders-service")],
    )
    await housekeeping(worker)
    old, fresh = [str(r.id) for r in await remediations(worker)]

    await backdate(worker, old, created_at=timedelta(hours=1))
    r = await api.post(f"{V1}/remediations/{old}/approve", headers=ALICE)
    assert r.status_code == 409 and "expired" in r.json()["error"]["message"]
    assert (await api.get(f"{V1}/remediations/{old}")).json()["status"] == "expired"

    assert (await api.post(f"{V1}/remediations/{fresh}/approve", headers=ALICE)).status_code == 202
    await backdate(worker, fresh, decided_at=timedelta(minutes=10))
    out = await execute(worker, fresh)
    assert out["ok"] is False and "approval expired" in out["error"]
    assert worker.engine.service_state("orders-service")["rollout_in_progress"] is False


async def test_housekeeping_voids_lost_approvals_and_expires_resolved_incidents(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    await store_report(
        worker,
        incident,
        [rec("restart_service", "inventory-service"), rec("restart_service", "orders-service")],
    )
    await housekeeping(worker)
    approved, pending = [str(r.id) for r in await remediations(worker)]
    await api.post(f"{V1}/remediations/{approved}/approve", headers=ALICE)
    await backdate(worker, approved, decided_at=timedelta(minutes=10))  # job never ran
    await api.patch(f"{V1}/incidents/INC-1", json={"status": "resolved", "actor": "alice"})

    assert await housekeeping(worker) == {"proposed": 0, "expired": 1, "voided": 1}
    by_id = {str(r.id): r for r in await remediations(worker)}
    assert by_id[approved].status is RemediationStatus.FAILED
    assert by_id[pending].status is RemediationStatus.EXPIRED
    assert by_id[pending].decision_note == "the incident was resolved"


async def test_engine_crash_and_worker_restart_end_in_failed(
    api: AsyncClient, worker: WorkerState, incident: Incident, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store_report(
        worker,
        incident,
        [rec("restart_service", "inventory-service"), rec("restart_service", "orders-service")],
    )
    await housekeeping(worker)
    crashing, interrupted = [str(r.id) for r in await remediations(worker)]
    for rid in (crashing, interrupted):
        assert (
            await api.post(f"{V1}/remediations/{rid}/approve", headers=ALICE)
        ).status_code == 202

    def boom(*_: Any) -> Any:
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(worker.engine, "restart_service", boom)
    out = await execute(worker, crashing)
    assert out["ok"] is False and "internal error: RuntimeError" in out["error"]

    async with worker.sessionmaker() as s:  # a worker died mid-execution
        await s.execute(
            update(Remediation)
            .where(Remediation.id == uuid.UUID(interrupted))
            .values(status=RemediationStatus.EXECUTING)
        )
        await s.commit()
    async with worker.sessionmaker() as s:
        assert await remediation.fail_interrupted(s, utcnow()) == 1
        await s.commit()
    detail = (await api.get(f"{V1}/remediations/{interrupted}")).json()
    assert detail["status"] == "failed" and "restarted during execution" in detail["error"]


async def test_audit_log_is_append_only_in_the_database(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    await store_report(worker, incident, [rec("restart_service", "inventory-service")])
    await housekeeping(worker)
    for sql in ("UPDATE audit_log SET actor = 'mallory'", "DELETE FROM audit_log"):
        async with worker.sessionmaker() as s:
            with pytest.raises(DBAPIError, match="append-only"):
                await s.execute(text(sql))
    entries = (await api.get(f"{V1}/audit")).json()
    assert [e["actor"] for e in entries] == ["agent"]


async def test_action_catalogue_endpoint(api: AsyncClient) -> None:
    acts = {a["action"]: a for a in (await api.get(f"{V1}/remediations/actions")).json()}
    assert acts["clear_cache"]["applicable_services"] == ["redis-cache"]
    assert "postgres-primary" not in acts["scale_service"]["applicable_services"]
    assert acts["scale_service"]["needs_replicas"] is True


async def test_status_filter_is_the_approval_queue(
    api: AsyncClient, worker: WorkerState, incident: Incident
) -> None:
    await store_report(
        worker,
        incident,
        [rec("restart_service", "inventory-service"), rec("clear_cache", "orders-service")],
    )
    await housekeeping(worker)
    queue = (await api.get(f"{V1}/remediations", params={"status": "proposed"})).json()
    assert [q["action"] for q in queue] == ["restart_service"]
    assert queue[0]["incident_ref"] == "INC-1" and queue[0]["incident_id"] == str(incident.id)
