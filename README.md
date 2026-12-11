# SentinelAI

An AI-assisted cloud operations platform: it monitors a simulated distributed
fleet, detects anomalies, has a Claude tool-using agent investigate incidents
against real (simulated) evidence, and proposes remediations that only run
after a human approves them.

> **Status:** Milestone 5 of 7 — human-approved remediation. See [Roadmap](#roadmap).

Design rationale, data model and the agent safety boundary are in
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Stack

| Layer | Tech |
|---|---|
| API | Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async) + asyncpg, Alembic |
| Data | PostgreSQL 16 (system of record), Redis 7 (queue, cache, locks) |
| AI | Anthropic Claude API (Sonnet 5.5): strict tool use, adaptive thinking, prompt caching |
| Observability | Prometheus, Grafana, structured JSON logs with request IDs |
| Frontend | React 19, TypeScript, Tailwind CSS v4, Vite, Recharts *(Milestone 6)* |
| Tests | Pytest, pytest-asyncio, httpx — integration tests use real Postgres/Redis |

---

## Quick start (Docker)

Requires Docker with Compose v2.

```bash
cp .env.example .env          # then edit the passwords
docker compose up --build -d
docker compose ps             # wait until api shows "healthy"
```

| URL | What |
|---|---|
| http://localhost:5173 | Dashboard (live fleet health) |
| http://localhost:8000/docs | API docs (OpenAPI) |
| http://localhost:8000/api/v1/health/ready | Readiness (Postgres + Redis) |
| http://localhost:8000/metrics | Prometheus metrics for the API |
| http://localhost:9090 | Prometheus |
| http://localhost:3000 | Grafana (`GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD`) |

The `worker` service runs the simulated fleet. On first start it backfills
an hour of history, then ticks every 5 seconds.

### Try a failure scenario

```bash
make fault svc=postgres-primary type=slow_queries     # watch pools exhaust in callers
make fault svc=orders-service type=db_connection_leak # a local slow-burn incident
make fault svc=orders-service type=latency_regression # a "routine" deploy that isn't
```

Then watch the dashboard: within seconds detection opens an incident
(Active incidents panel), groups the cascade into it and links the evidence
logs. Clear the fault and it records recovery, then auto-resolves after 10
quiet minutes if nobody acknowledged it. `GET /api/v1/simulation/fault-types` lists every
scenario and which services it applies to; `GET /api/v1/simulation/status`
shows active faults (each has an id you can `DELETE /api/v1/simulation/faults/{id}`).

Run the tests inside the stack:

```bash
make test          # all backend tests (unit + integration)
make test-unit     # unit tests only
make lint          # ruff + mypy (strict)
make fe-check      # frontend type-check + production build
```

> If you created the Postgres volume **before** pulling this version, the test
> database won't exist (the init script only runs on a fresh volume). Either
> `docker compose down -v` to recreate, or create it once:
> `docker compose exec postgres createdb -U sentinel sentinel_test`.

---

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/services` | Fleet overview: every service with live health and latest metrics |
| `GET /api/v1/services/{name}` | Detail incl. dependencies and dependents |
| `GET /api/v1/services/{name}/health` | Health status with reasons (`healthy`/`degraded`/`down`/`unknown`) |
| `GET /api/v1/services/{name}/metrics?minutes=60` | Time series (≤180 min) |
| `GET /api/v1/logs?service=&level=&q=&minutes=&cursor=` | Log search, newest first, keyset-paginated |
| `POST /api/v1/logs/batch` | Log ingestion; partial acceptance with per-record rejections |
| `GET /api/v1/deployments?service=&hours=` | Deployment and rollback history |
| `GET /api/v1/incidents?active=true&severity=` | Incidents with services and active-anomaly counts |
| `GET /api/v1/incidents/{ref}` | Detail by `INC-12`, `12` or UUID: anomalies + timeline |
| `POST /api/v1/incidents` | Open an incident manually |
| `PATCH /api/v1/incidents/{ref}` | Status (state machine), severity, note — row-locked |
| `POST /api/v1/incidents/{ref}/notes` | Timeline note |
| `GET /api/v1/incidents/{ref}/logs` | Evidence logs linked by detection |
| `GET /api/v1/anomalies?status=active` | Anomalies across incidents |
| `POST /api/v1/incidents/{ref}/investigations` | Queue an AI investigation (409 if one is running, 503 without an API key) |
| `GET /api/v1/investigations/{id}` | Investigation with every model and tool step |
| `GET /api/v1/incidents/{ref}/report` | Latest report (complete or partial) |
| `GET /api/v1/remediations?status=proposed` | The approval queue (any status filter) |
| `GET /api/v1/incidents/{ref}/remediations` | An incident's remediations, with live impact preview |
| `POST /api/v1/incidents/{ref}/remediations` | Propose an action by hand 🔒 |
| `POST /api/v1/remediations/{id}/approve` | Approve and queue for execution 🔒 (409 if decided, expired or the service is busy) |
| `POST /api/v1/remediations/{id}/reject` | Reject with a reason 🔒 |
| `GET /api/v1/remediations/actions` | The action catalogue and where each action applies |
| `GET /api/v1/audit?incident=&entity_id=&actor=` | Append-only audit log |
| `/api/v1/simulation/*` | Fault injection and simulator status (not mounted in production) |

🔒 = needs `Authorization: Bearer <operator token>` (see `OPERATOR_TOKENS`).
Full schema at `/docs`.

---

## AI investigation

Needs `ANTHROPIC_API_KEY` in `.env` (restart the stack after adding it).

```bash
make fault svc=orders-service type=db_connection_leak
make investigate inc=INC-1
```

`make investigate` runs the agent in your terminal and prints each model turn
and tool call (with its evidence ID) as it happens, then the report: summary,
root cause with status and confidence, confirmed findings vs hypotheses, and
recommended remediations. The same investigation is available through the API
(`POST /api/v1/incidents/INC-1/investigations`, then
`GET /api/v1/incidents/INC-1/report`) and on the incident timeline.

The agent can only read. It has seven read-only tools; remediations it
recommends are data in the report. The worker turns them into proposals, and
nothing runs until an operator approves one (next section). The CLI prints the number of model and tool calls, tokens used
and an estimated cost for each run.

---

## Remediation (human-approved)

The agent proposes; a human decides; only the worker's executor acts.

```bash
make fault svc=orders-service type=latency_regression   # a deploy that isn't routine
make investigate inc=INC-1                              # report recommends a rollback
make remediations inc=INC-1                             # proposal + impact preview
make approve rem=<id> token=<operator token>            # executes within seconds
make audit inc=INC-1                                    # who proposed, approved, ran it
```

Five actions, each modelled in the simulator with realistic side effects:

| Action | Applies to | What happens in the fleet |
|---|---|---|
| `rollback_deployment` | API services | Returns to the previous version; refused if the service was deployed again since the proposal |
| `restart_service` | any | Rolling restart, one instance at a time; frees leaked memory/connections (a leak *recurs* if its cause remains) |
| `scale_service` | API services | New instances ready after ~30 s; refused if pools could exceed Postgres `max_connections` |
| `clear_cache` | cache | Ends an eviction storm; hit rate halves and re-warms over ~60 s, loading the DB |
| `adjust_resources` | API, database | CPU/memory limits ×1.5 (max twice) via a rolling restart |

Safety properties, each covered by a test:

- **Authenticated approval.** Approve/reject need an operator token; the
  token's name — not a request field — is recorded as the approver.
- **Exactly one approval, at most one execution.** Status changes are
  compare-and-set; a partial unique index allows one approved/executing action
  per service; the job id is derived from the remediation and never retried.
- **Re-validated at execution.** Stale approvals (5 min), stale proposals
  (30 min), resolved incidents and a fleet that has moved on are refused.
- **The executor is the only path.** A test checks that nothing else calls
  the engine's operations, and the agent package can't import remediation code.
- **Append-only audit.** A database trigger rejects `UPDATE`/`DELETE` on
  `audit_log`.

Details: ARCHITECTURE.md §9.

---

## Detection quality

`make evaluate` (or `python -m app.detection.evaluate --seeds 1 2 3`) replays
the simulator through the production detectors and prints false positives,
time-to-detect, grouping and recovery for every scenario. Current results
(seeds 1–3, 24 fault-free hours):

| Scenario | Time to detect | Incidents per fault | Early warning |
|---|---|---|---|
| Service outage | 0 s | 1 | — |
| Slow queries, bad deploy, error burst, CPU, cache | 5–10 s | 1 | — |
| DB connection leak | 20–25 s | 1 | 60–70 s before pool breach |
| Memory leak | 85–115 s | 1 | 4.4–5.5 min before first OOM kill |
| **No fault (24 h)** | — | **0 false positives** | |

Measured on the simulator; real telemetry is noisier. See ARCHITECTURE.md §7.

---

## Local development (without Docker for the app)

Run Postgres and Redis however you like (e.g. `docker compose up -d postgres redis`),
then:

```bash
# Backend
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp ../.env.example .env                     # DATABASE_URL / REDIS_URL point at localhost
alembic upgrade head
uvicorn app.main:create_app --factory --reload
arq app.worker.settings.WorkerSettings      # separate terminal: the simulator

# Tests (create a test DB first: createdb -U sentinel sentinel_test)
pytest -q

# Frontend (separate terminal)
cd frontend
npm install
npm run dev                                  # proxies /api to localhost:8000
```

Integration tests read `TEST_DATABASE_URL` and `TEST_REDIS_URL`
(defaults: `postgresql+asyncpg://sentinel:sentinel@localhost:5432/sentinel_test`
and `redis://localhost:6379/15`).

---

## Configuration

All configuration is via environment variables, validated at startup by
`app/core/config.py`. The app refuses to start with a malformed value.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `DATABASE_URL` | yes | — | `postgresql://` is accepted and normalised to `postgresql+asyncpg://` |
| `REDIS_URL` | yes | — | `redis://` or `rediss://` |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | Compose | — | Used by the postgres container and to build `DATABASE_URL` in Compose |
| `ENVIRONMENT` | no | `development` | `development` \| `test` \| `production` |
| `LOG_LEVEL` | no | `INFO` | |
| `LOG_JSON` | no | `true` | `false` for human-readable local logs |
| `CORS_ORIGINS` | no | `["http://localhost:5173"]` | JSON list |
| `ANTHROPIC_API_KEY` | for investigations | — | Stored as `SecretStr`; never logged |
| `ANTHROPIC_MODEL` | no | `claude-sonnet-5-5` | |
| `AGENT_EFFORT` | no | `medium` | `low` / `medium` / `high` |
| `AGENT_MAX_TOOL_CALLS` | no | `20` | Hard budget per investigation |
| `AGENT_AUTO_INVESTIGATE` | no | `false` | Investigate new SEV1/SEV2 incidents automatically |
| `OPERATOR_TOKENS` | for approvals | `{}` | JSON `{"name": "token"}`; tokens ≥16 chars, unique. Empty = approvals return 503 |
| `REMEDIATION_PROPOSAL_TTL_MINUTES` | no | `30` | Undecided proposals expire (stale evidence) |
| `REMEDIATION_APPROVAL_TTL_S` | no | `300` | Approvals not executed in time are void |
| `REMEDIATION_FOUR_EYES` | no | `false` | A manual proposer can't approve their own proposal |
| `SIM_SEED` | no | `42` | Same seed → same simulated world |
| `SIM_TICK_SECONDS` | no | `5` | Must divide 60 |
| `SIM_BACKFILL_MINUTES` | no | `60` | History generated on worker start (gap only) |
| `TELEMETRY_RETENTION_HOURS` | no | `24` | Older metrics and logs are pruned every 15 min |
| `INCIDENT_AUTO_RESOLVE_MINUTES` | no | `10` | Untouched incidents auto-resolve after this much quiet |
| `SIMULATION_CONTROL_ENABLED` | no | `true` | Fault-injection API; never mounted when `ENVIRONMENT=production` |
| `GRAFANA_ADMIN_PASSWORD` | Compose | — | |

---

## Project layout

```
sentinelai/
├── backend/
│   ├── app/
│   │   ├── main.py            # app factory + lifespan
│   │   ├── core/ domain/      # config, logging, errors; shared enums
│   │   ├── db/ models/        # engine/session, SQLAlchemy tables
│   │   ├── schemas/           # Pydantic request/response models
│   │   ├── repositories/      # data access (catalog, telemetry)
│   │   ├── api/               # routers + dependencies
│   │   ├── simulation/        # pure fleet simulator: topology, faults, engine
│   │   ├── monitoring/        # health evaluation, Redis snapshot cache
│   │   ├── logs/              # log ingestion
│   │   ├── detection/         # detectors, correlation planner, evaluation harness
│   │   ├── agent/             # tools, report schema, orchestrator loop, CLI
│   │   ├── remediation/       # action catalogue, approval workflow, executor
│   │   ├── worker/            # arq jobs: tick, detect, backfill, faults, retention
│   │   └── observability/     # Prometheus metrics, request-context middleware
│   ├── alembic/               # migrations
│   └── tests/{unit,integration}/
├── frontend/src/
│   ├── api/                   # typed client + response types
│   ├── hooks/                 # usePolling
│   └── components/
├── infra/                     # prometheus, grafana provisioning, postgres init
├── docs/ARCHITECTURE.md
└── docker-compose.yml
```

How the simulator models traffic, queueing, connection pools and failure
propagation is in ARCHITECTURE.md §6.

---

## Roadmap

- [x] **M1 — Foundation:** architecture, app factory, config, structured logging,
      health/readiness, Prometheus metrics, Alembic, Compose, dashboard shell
- [x] **M2 — Infrastructure simulation:** 8-service dependency graph, metrics, logs, deployments,
      8 failure scenarios, health evaluation, arq worker, fleet dashboard
- [x] **M3 — Monitoring & anomaly detection:** threshold + robust z-score detectors, topology-aware
      correlation, incident lifecycle and timeline, evidence linking, evaluation harness
- [x] **M4 — AI investigation agent:** 7 read-only tools, bounded loop, evidence-grounded reports,
      full audit trail, CLI + API
- [x] **M5 — Remediation:** approval state machine, authenticated approvals, simulated
      execution with live re-validation, append-only audit log
- [ ] **M6 — Dashboard:** metrics charts, incidents, investigations, approvals
- [ ] **M7 — Hardening:** failure-mode tests, performance, production images, deployment
