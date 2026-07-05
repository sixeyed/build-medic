# Build Medic

**An AI agent that keeps a CI build farm healthy. It watches integration-test
stacks come up, diagnoses the ones that don't become ready, and applies a narrow
set of sanctioned fixes - so tests run against a healthy system instead of
failing on infrastructure noise.**

> Described in the blog post at https://blog.sixeyed.com/l/build-medic

On a busy on-prem build platform, integration tests share a cluster - and a test
run can fail for reasons that have nothing to do with the code under test. A
stack mis-deploys, a node gets cordoned, a dependency drops out for a minute.
Those failures are noise: a human eventually looks, sees "not my bug", retries
and moves on. Build Medic is the agent that looks *first*. It sits in the
cluster, notices a stack that isn't coming up, works out **why**, and either
fixes it before the tests run or escalates to a human with an accurate
diagnosis - so the build result reflects the code, not the weather in the
cluster.

It's built on the [Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk),
and it's deliberately **bounded**: the agent can only act through a short list
of named, audited Kubernetes operations. It never gets raw `kubectl`.

> This repo is a self-contained demo of the pattern. You get the whole platform
> - a sample server, a per-client stack chart, the agent, a fault-injection
> suite, and a GitHub Actions pipeline that runs it all on self-hosted runners.

---

## How it works

```
 GitHub Actions (self-hosted ARC runners, in-cluster)
   │  per build: deploy N isolated stacks, run the sharded test suite
   ▼
 ┌─ ci-run-<id> namespace ──────────────────────────────┐
 │  stack 0   stack 1   stack 2   stack 3                │      ┌──────────────┐
 │  server ── db        …         …                      │◀────▶│  Build Medic │
 │  (StatefulSets, one client each)                      │ watch│   (agent)    │
 └───────────────────────────────────────────────────────┘      └──────┬───────┘
                                                                        │ escalate / resolve
                                                                        ▼
                                                                   Rocket.Chat
```

- **The server** (`backend/`) is a small FastAPI + Postgres app with an *honest*
  readiness probe: `/readyz` runs a real, time-bounded DB query and returns 503
  with a logged reason (`database unreachable`) when the database isn't
  reachable, instead of reporting ready while broken. That honest signal is what
  lets the agent tell a DB-connectivity fault from a generic not-ready pod.
- **Each build** deploys several isolated per-client stacks (`charts/server/`)
  into an ephemeral namespace and runs the integration suite sharded across
  them, so every client exercises its own server + database.
- **The agent** (`agent/`) runs as one long-lived Deployment. It watches the
  build namespaces and remediates stacks that get stuck - see below.
- **Faults** (`chaos/`) are injected to exercise the agent: spec drift, node
  cordons, and sustained network faults via [Chaos Mesh](https://chaos-mesh.org/).

The full design lives in [`docs/`](docs/) - start at
[`docs/design.md`](docs/design.md).

---

## Agent design

The agent has a narrow job: **get a stuck stack to Ready, or escalate
honestly.** And it has one hard constraint - it needs to be *safe to run
unattended in a shared cluster*. Everything in the design follows from those
two.

### A single, farm-wide reconcile loop

There's one agent for the whole farm - a single Deployment, not one per build.
It runs a poll loop (`agent/build_medic/main.py`): every few seconds it sweeps
the namespaces labelled `medic/watch=true`, checks the health of each server
StatefulSet, and starts one bounded remediation *episode* for any stack that's
been not-ready **longer than a debounce window**. The debounce is what stops it
acting on a pod that's merely still starting, and a concurrency cap keeps the
cost and the blast radius predictable. A watch/informer is the production
upgrade - the poll loop behaves identically for this purpose and it's far
simpler.

### Two tiers: playbook first, LLM second

```
stuck stack ─▶ tier 1: deterministic playbook ──fixed?──▶ ✅ resolve
                     │ no drift it recognises
                     ▼
              tier 2: LLM diagnosis (Claude Agent SDK) ──fixed?──▶ ✅ resolve
                     │ can't durably fix
                     ▼
              escalate to a human (once)
```

**Tier 1 is a deterministic playbook - no LLM.** Most failures on a build farm
are *catalogued* drift: a wrong image tag, replicas scaled to zero, a bad
command override. Each stack is stamped with its intended spec
(`medic/expected-image` / `-replicas` / `-command` annotations), so tier 1
compares the live spec to that intent and reconciles the difference with a JSON
Patch. It's instant, it's free, and it can't hallucinate - the common cases
never make a model call.

**Tier 2 is LLM diagnosis, with the Claude Agent SDK.** When there's no drift
the playbook recognises, the fault is *novel* - the cause isn't in the pod's own
spec. Now the agent runs an observe→decide→act loop: it reads pod status,
events and logs (and the cluster nodes) to work back to a root cause, then
applies a single sanctioned remediation. This is where the smarts show: a pod
stuck `Pending` only reports `node(s) were unschedulable`, so the agent has to
call `get_nodes`, discover the cordon, and `uncordon_node` to fix it.

### The agent acts only through named, audited tools

The LLM never gets a shell. It sees two small in-process MCP servers
(`agent/build_medic/mcp_k8s.py`, `mcp_notify.py`) and nothing else:

| Read (diagnosis) | Write (sanctioned remediations) | Notify |
|---|---|---|
| `get_pod_status` | `reconcile_to_intent` - restore spec to its intent | `rocketchat` - escalate |
| `describe_pod` | `restart_pod` - delete a pod; the StatefulSet recreates it | |
| `get_pod_events` | `rollback_release` - revert image drift to last-good | |
| `get_pod_logs` | `uncordon_node` - clear a node cordon (privileged) | |
| `get_nodes` | | |

The guardrails are all enforced in code, not left to the prompt:

- **The built-in Claude Code tools are disabled** (`Bash`, `Read`, `Write`,
  `WebFetch`, `Task`, …) and the host's settings/skills are not loaded
  (`setting_sources=[]`), so the agent can only use the tools above.
- **Every write goes through a `can_use_tool` gate** that logs it - an audit
  point for each action the agent takes.
- **Privileged actions are RBAC-gated.** `uncordon_node` patches a
  cluster-scoped object; the chart only grants that verb when `allowNodePatch`
  is set.
- **Each episode is capped** by turns and a USD budget, so a confused agent
  can't loop or run up a bill.

### Escalate honestly, and never go silent

An episode ends one of two ways, and the agent tells a human either way (with a
clickable link to the GitHub Actions run when `MEDIC_GITHUB_REPO` is set):

- **Resolution** - it took a sanctioned action and the stack reached Ready. It
  posts a ✅ note with the action taken. It stays quiet if it did nothing (a
  stack that self-healed isn't its doing).
- **Escalation** - it can't durably fix the stack. Either no remediation
  matches, or a fault keeps re-asserting after it acts - the signature of an
  active fault it can't remove, like a network partition. It posts one
  structured escalation and stops working that stack rather than thrashing.

Escalation happens **exactly once per fault**, and there's a deterministic
backstop: if the LLM ever ends an episode without escalating but the stack is
still broken, the reconcile loop escalates anyway. A broken stack never goes
silent.

---

## The four build modes

The integration pipeline
([`.github/workflows/integration.yaml`](.github/workflows/integration.yaml))
runs the same build under a `chaos_mode` input. The modes climb in difficulty
and map onto the agent's two tiers:

| Mode | Injected fault | Without the agent | With the agent |
|---|---|---|---|
| `none` | correct config | passes | unchanged |
| `misconfig` | one stack mutated post-deploy (typo'd image) | that slice fails | **tier 1** reconcile → **build passes** (no LLM call) |
| `chaos-recoverable` | all nodes cordoned, one pod forced `Pending` | that slice fails | **tier 2** LLM: `get_nodes` → find the cordon → `uncordon_node` → **build passes** |
| `chaos-unrecoverable` | sustained server↔DB `NetworkChaos` (partition / loss / delay, picked at random) | that slice fails | **tier 2** LLM diagnoses "database unreachable", can't remove a network fault → **escalates once**, build still fails but with an actionable alert |

---

## Running the demo

**Prerequisites:** [Docker](https://docs.docker.com/get-docker/),
[k3d](https://k3d.io/) (local mode), [PowerShell 7](https://learn.microsoft.com/powershell/)
(`pwsh`, for the bootstrap script), `kubectl`, [Helm](https://helm.sh/),
[Helmfile](https://helmfile.readthedocs.io/), [uv](https://docs.astral.sh/uv/)
(to run the agent or tests locally), and the [GitHub CLI](https://cli.github.com/)
(`gh`, to trigger workflows).

### Local (k3d)

```powershell
# Bring up the cluster, namespaces, RBAC, images, and the platform (ARC, Chaos
# Mesh, agent). Secrets are read from the environment (all optional locally):
#   ANTHROPIC_API_KEY   — enables tier 2 (playbook-only without it)
#   ROCKETCHAT_* / _WEBHOOK_URL — enables notifications (logged without them)
#   GH_RUNNER_TOKEN     — a PAT for ARC to register runners
pwsh infra/bootstrap.ps1 -DeployMedic
```

Then drive the scenarios directly against a stack:

```bash
chaos/demo.sh deploy    ci-run-demo 0
chaos/demo.sh misconfig ci-run-demo 0     # tier 1 reconcile
chaos/demo.sh cordon    ci-run-demo 0     # tier 2 diagnose + uncordon
chaos/demo.sh chaos     ci-run-demo 0     # tier 2 diagnose + escalate
chaos/demo.sh uncordon                    # cleanup
kubectl -n build-medic logs deploy/build-medic -f
```

If you want to iterate on the agent without rebuilding its image, run it from
your own machine against the cluster:

```bash
cd agent && uv venv && uv pip install -e '.[test]'
MEDIC_DEBOUNCE_S=5 MEDIC_POLL_INTERVAL_S=3 .venv/bin/python -m build_medic.main
```

### On a real cluster (self-hosted runners)

`deploy.py` brings up the whole platform against an existing cluster -
namespaces + RBAC, the secrets, and the Helmfile sync (ARC, Chaos Mesh, the
agent). It **reuses any secret already in the cluster** and only reads from the
environment for the ones that are missing, telling you what to export if a
required one isn't set:

```bash
./deploy.py                    # context/environment 'sc-k8s', agent deployed
./deploy.py --no-medic         # the agent-absent baseline
./deploy.py --context <ctx> -e <env>
```

Then trigger the build from the Actions tab (or `gh workflow run`) - the run
name shows the mode and whether the medic is active.

### With / without the agent, in one cluster

Deploy the agent once, then toggle it **per run** with `use_medic` - no
redeploy. The agent only watches namespaces labelled `medic/watch=true`, so
`use_medic=false` leaves the run unlabelled and the agent ignores it. That gives
you a clean baseline vs. remediated comparison:

```bash
# Baseline — the agent ignores these; every fault mode fails.
gh workflow run integration.yaml -f chaos_mode=misconfig           -f use_medic=false
gh workflow run integration.yaml -f chaos_mode=chaos-recoverable   -f use_medic=false
gh workflow run integration.yaml -f chaos_mode=chaos-unrecoverable -f use_medic=false

# Remediated — misconfig + chaos-recoverable now pass; chaos-unrecoverable
# still fails, but with one Rocket.Chat escalation.
gh workflow run integration.yaml -f chaos_mode=misconfig           -f use_medic=true
gh workflow run integration.yaml -f chaos_mode=chaos-recoverable   -f use_medic=true
gh workflow run integration.yaml -f chaos_mode=chaos-unrecoverable -f use_medic=true
```

---

## Setup notes

- **ARC auth.** The runners authenticate to GitHub with a PAT
  (`githubConfigSecret: github-token`, key `github_token`) or a GitHub App - see
  [`docs/infra.md`](docs/infra.md). Point `githubConfigUrl` (in
  `infra/environments/*.yaml`) at your own repo and match `runnerScaleSetName`
  to the workflows' `runs-on`.
- **Images.** This repo consumes the public `ghcr.io/sixeyed/{server,runner,agent}`
  images, so nothing needs building and no pull secrets are required. To build
  your own instead, run the Image CI
  ([`image-ci.yaml`](.github/workflows/image-ci.yaml)) manually (it pushes to
  `ghcr.io/<repo-owner>/…`) and point the overlays at your owner. If you keep the
  images private, set `ghcrPullSecret` and create a `ghcr-pull` secret in
  `arc-runners` and `build-medic`.
- **Agent secrets** (in the `build-medic` namespace): `anthropic-api`
  (`ANTHROPIC_API_KEY`) for tier 2, and a `rocketchat-webhook` secret holding the
  Rocket.Chat REST config (`ROCKETCHAT_URL` / `_TOKEN` / `_USER_ID` /
  `_CHANNEL`) for notifications. Set `config.githubRepo` (`owner/repo`) to get
  run links in escalations.

## Tests

```bash
cd agent   && uv run pytest    # reconcile-to-intent + config unit tests (standalone)
cd backend && uv run pytest    # integration suite — needs a live server + DB
```

The backend suite drives a running stack over HTTP (`SERVER_URL`, default
`http://localhost:8000`) and gates on `/readyz`, so it only passes against a
deployed server - in CI it runs in-cluster, sharded across the per-client
stacks.

Lint and format with [ruff](https://docs.astral.sh/ruff/) from the repo root:
`uvx ruff check . && uvx ruff format --check .` (config in `ruff.toml`).

## Repository layout

| Path | What |
|---|---|
| `agent/` | the Build Medic agent - reconcile loop, playbook, MCP tools, LLM tier |
| `backend/` | the sample FastAPI + Postgres server with the honest `/readyz` |
| `charts/server/` | per-client stack (StatefulSets, the `medic/*` intent contract) |
| `charts/build-medic/` | the agent Deployment + RBAC |
| `chaos/` | fault injectors (misconfig, node cordon) + Chaos Mesh experiments + `demo.sh` |
| `infra/` | Helmfile + overlays (ARC, Chaos Mesh, agent), bootstrap, manifests |
| `.github/workflows/` | Image CI and the four-mode integration pipeline |
| `docs/` | the full design docs |

## License

[MIT](LICENSE)
