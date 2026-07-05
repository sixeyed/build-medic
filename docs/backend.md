# Backend Server — Component Spec

> Part of the Build Medic prototype. See [`design.md`](design.md) for the
> overall architecture.

## Responsibilities

A small Python REST server backed by Postgres. Its job in this prototype is to
be a realistic deployment target: something that has a real startup dependency
(the database), a meaningful readiness signal, and enough surface to fail in
the catalogued ways the build-medic repairs.

## Stack

- **Language / framework:** Python (>=3.12, per `pyproject.toml`) with FastAPI
  (ASGI, first-class async, built-in OpenAPI). Flask is an acceptable substitute
  if preferred.
- **Server:** Uvicorn.
- **Database:** PostgreSQL, reached over its own stable DNS name (see
  Deployment shape below).
- **DB access:** SQLAlchemy (async, with `asyncpg`) and a connection pool.
  There is no Alembic: the `items` table is created at startup via `init_db()`
  (`Base.metadata.create_all`). Because the database is a separate pod that
  often comes up after the server, schema creation is retried in the background
  by `_ensure_schema()` until the DB is reachable, and `/readyz` stays not-ready
  until it succeeds.

## API surface (sketch)

The exact endpoints are not important for the prototype, only that they
exercise the database. A minimal set:

- `GET /healthz` — liveness; process is up. No DB call.
- `GET /readyz` — readiness. Returns 503 `schema not initialised` until the
  background schema-create has succeeded; then **runs a trivial DB query**
  (`SELECT 1`) bounded by a short timeout (`readyz_db_timeout_s`, default 2.0s)
  so an unreachable DB fails fast instead of hanging to the probe deadline. On
  failure it **logs** the reason (`/readyz not-ready: database unreachable …`)
  and returns 503 with that reason. Returns 200 only when the schema exists
  **and** the database is reachable. This honest, fast-failing readiness is what
  lets the build-medic diagnose a DB-connectivity fault rather than wait on a
  hung probe.
- `GET /items` / `POST /items` — a trivial CRUD resource the integration tests
  drive.
- `GET /items/{item_id}` — fetch a single item; returns it or 404 if absent.

The readiness endpoint is the contract that matters most: it is what
Kubernetes uses to gate traffic, and it is the primary signal the build-medic
reads when deciding whether a stack is healthy. Make it honest — a server that
reports Ready while its database is down defeats the whole exercise.

## Health and readiness probes

- **Liveness probe** → `GET /healthz`. Restarts a wedged process.
- **Readiness probe** → `GET /readyz`. Keeps the pod out of rotation until the
  database connection is established.

These map directly onto failure modes:

- DB down ⇒ `/readyz` fails ⇒ pod never Ready ⇒ build-medic sees a stuck stack and
  works the database-dependency remediation.
- Bad config / missing env ⇒ process crashloops or never passes readiness ⇒
  build-medic sees the terminal state and acts.

The integration suite (`tests/conftest.py`) is HTTP-driven against a live server
via `SERVER_URL` (split across clients with pytest-split). A session-scoped,
autouse gate `require_server_stably_ready` requires N consecutive `/readyz=200`
polls (default 4) before any test runs, so a flapping server (e.g. OOM →
restart → OOM briefly answering 200) does not pass.

## Packaging

- Single container image, built per run and tagged with the commit SHA.
- All configuration via environment variables (12-factor): database host, port,
  name, credentials (from a Secret), pool size, `readyz_db_timeout_s` (the
  `/readyz` ping timeout), log level.
- The database host is **not** hard-coded — it is templated from the client
  index so each server points at its own database (see below).

## Deployment shape

The server is deployed as a **single-pod StatefulSet** with a headless Service,
once per client step. For client `k`:

- StatefulSet `server-sts-k`, pod `server-sts-k-0`.
- Headless Service `server-sts-k`, giving DNS
  `server-sts-k-0.server-sts-k.<ns>.svc.cluster.local`.
- A matching database StatefulSet `db-sts-k` / pod `db-sts-k-0` with its own
  headless Service and a PVC from `volumeClaimTemplates`.
- The server's `DB_HOST` is set to `db-sts-k-0.db-sts-k.<ns>.svc.cluster.local`.

Rationale for StatefulSet over Deployment (stable identity, stable DNS, stable
PVC, survives the build-medic's kill-and-recreate) is in [`design.md`](design.md).

Every object carries the label `client: <k>` for failure attribution.

## Helm chart

One chart, instantiated once per client as its own release. Key values:

- `client` — the index `k`; used to template all names and the `client` label.
- `image.repository`, `image.tag` — the server image; **`image.tag` is the
  knob the chaos run flips to a bad value to induce ImagePullBackOff.**
- `resources.limits.memory` — **the knob flipped low to induce OOMKilled.**
- `db.*` — database image, storage size, credentials Secret reference.
- `readiness.*` — probe path and timing; a bad value here induces the
  never-Ready failure mode.

The chart and its values are the surface through which deploy-time failures are
injected, so keep these values cleanly overridable from the workflow.

## Failure surfaces the build-medic cares about

| Surface | Misconfiguration | Observable state |
|---|---|---|
| `image.tag` | non-existent tag | ImagePullBackOff |
| `resources.limits.memory` | too low | OOMKilled / CrashLoopBackOff |
| `readiness` probe | wrong path / port | Running, never Ready |
| `DB_HOST` / db pod | db unreachable | `/readyz` fails, server crashloops |

## Open questions

- Whether the database is plain Postgres in a StatefulSet or an operator-managed
  instance. For the prototype, a single Postgres pod per stack is simplest.
- Seed/migration strategy at startup (init container vs. app-run migrations)
  and how that interacts with readiness timing.
- Whether `/readyz` should distinguish "DB starting" from "DB failed" to help
  the build-medic choose between waiting and acting.
