# GitHub Actions Workflows — Component Spec

> Part of the Build Medic prototype. See [`design.md`](design.md) for the
> overall architecture.

## Two workflows

1. **Image CI** — runs on **GitHub-hosted runners**. It builds **three** images
   via a matrix — `server` (from `backend/`), `runner` (the custom ARC runner),
   and `agent` (the build-medic) — and pushes each to GHCR tagged with both the
   commit `:SHA` and `:latest`. It triggers on `workflow_dispatch` only — run it
   manually when an image needs rebuilding; there is **no push or PR trigger**.
   Nothing cluster-specific; it
   does not touch the self-hosted runners and needs no in-cluster build machinery.
2. **Integration test pipeline** — runs on the **self-hosted ARC runners**
   in-cluster. It deploys the per-client stacks, runs the sharded tests, and
   (optionally) injects chaos, while the build-medic remediates. It *consumes*
   the server image the Image CI produced (by tag, `:latest` by default); it
   never builds an image.

The rest of this doc is the integration test pipeline.

## Runner model

The integration pipeline runs on **ephemeral pods in the cluster**, managed by
Actions Runner Controller (ARC): a fresh runner pod per job in the
`arc-runners` namespace, torn down afterwards. Nothing runs as a process on a
VM and there is no runner deployment outside Kubernetes. (The legacy
"runner binary under systemd on a box" model is explicitly not used.) This
matters for two reasons:

- The runners can reach in-cluster Services directly (the per-client server
  DNS names) without ingress.
- The runner pods are themselves cluster workloads the build-medic watches; a
  runner stuck Pending on a cordoned node is a case the build-medic handles.

The build-medic is **not** a job in this workflow. It is a long-lived, farm-wide
Deployment that already exists and watches every build namespace. The workflow
just provisions stacks; the build-medic reacts. See [`agent.md`](agent.md).

### Runner image

The default ARC runner image carries only the runner agent and git, so a
**custom runner image** is used, baked with the deploy/test toolchain:
`kubectl`, `helm`, `helmfile`, `gh`, and `python` + `pytest` + `pytest-split`.
No build tooling is needed in this image — image building happens on the
hosted-runner Image CI. The custom image is built and pushed to GHCR (the Image
CI can build it too) and referenced from the runner scale set values (see
[`infra.md`](infra.md)).

## Workflow inputs

The injection mode is a workflow input so the same pipeline runs all four
[`chaos.md`](chaos.md) modes:

```yaml
run-name: >-
  integration | mode ${{ inputs.chaos_mode == 'none' && '1' || ... }} (${{ inputs.chaos_mode }}) | medic ${{ inputs.use_medic && 'on' || 'off' }}

on:
  workflow_dispatch:            # manual only — a push must not start a farm run
    inputs:
      chaos_mode:
        description: Injection mode for this run
        type: choice
        options: [none, misconfig, chaos-recoverable, chaos-unrecoverable]
        default: none
      use_medic:
        description: Let the build-medic remediate this run (labels the namespace)
        type: boolean
        default: true
```

The pipeline is **manual-trigger only** (`workflow_dispatch`): it deploys stacks
and injects faults on a shared cluster, so it should never fire automatically on
a push. `none` is the default mode; `misconfig`, `chaos-recoverable`, and
`chaos-unrecoverable` are selected to exercise the build-medic. The in-job
injection step is gated on this input. A dynamic `run-name` surfaces the mode
number/name and whether the medic is active (e.g. `integration | mode 3
(chaos-recoverable) | medic on`) so runs are legible at a glance in the Actions
list.

`use_medic` (default `true`) toggles whether the **deployed** agent acts on this
run, without redeploying it. The agent only watches namespaces labelled
`medic/watch=true`; provision applies that label only when `use_medic=true`, so
`use_medic=false` produces a baseline "without the agent" run (the agent ignores
the unlabelled namespace) in the very same cluster. This is the per-run
equivalent of the coarser Helmfile `deployMedic` gate, which removes the agent
entirely.

## Job graph

The integration pipeline assumes the server image already exists in GHCR (built
by the Image CI). It does not build.

```
provision  ─▶  client (matrix ×N)  ─▶  teardown (always)
                   │
                   └─ in-job inject step (only on the CHAOS_TARGET client,
                      when chaos_mode != none) + a grace sleep before tests
```

- **provision** — create the ephemeral namespace `ci-run-${run_id}` and, when
  `use_medic=true`, label it for the build-medic to watch (`medic/watch=true`).
  (This demo pulls public images, so no pull secret is created. If you use
  private GHCR packages, add a `ghcr-pull` docker-registry secret here from a
  `GHCR_TOKEN` repo secret and pass `--set imagePullSecrets[0].name=ghcr-pull`
  to the client deploy.)
- **client** — the deliberate fan-out (see below). One matrix entry per client;
  entries run in parallel. When `chaos_mode != none`, an **in-job inject step**
  runs on the single `CHAOS_TARGET` client (fixed at `0`) only, then sleeps
  `${MEDIC_GRACE:-30}` to give the build-medic a chance to remediate before the
  test slice runs (see Injection below).
- **teardown** — runs with `if: always()` so a failed test run still cleans up.
  It uncordons all nodes (`chaos/node/uncordon-nodes.sh`, `continue-on-error` so
  a baseline cordon run can't wedge the next build), clears any Chaos Mesh
  experiments (`kubectl delete podchaos,networkchaos,stresschaos --all`) so their
  finalizers don't block the delete, `helm uninstall`s every client release, and
  deletes the namespace.

## Sharding (deliberate fan-out)

The test suite is split across N client steps using a matrix. This is **not**
load balancing across replicas — each client gets its own isolated stack and
runs a fixed slice of the suite against it. The suite is **19 tests across 4
client slices**, each a full-stack create→read round-trip (gated by a readiness
check), so every slice meaningfully exercises its own server and database.

```yaml
strategy:
  fail-fast: false        # one bad stack must not cancel the others
  matrix:
    client: [0, 1, 2, 3]  # N client steps
```

`fail-fast: false` is important: the whole point of per-client isolation is
that a failure in one slice does not abort the others while the build-medic
repairs the bad stack.

## Per-client deploy

Each client step deploys its **own** Helm release (see [`backend.md`](backend.md)
for the chart):

```bash
helm upgrade --install "stack-${{ matrix.client }}" ./charts/server \
  --namespace "ci-run-${{ github.run_id }}" \
  --set client="${{ matrix.client }}" \
  --set image.repository="$IMAGE_REPO" \
  --set image.tag="$IMAGE_TAG" \
  --set image.pullPolicy=Always \
  --wait --timeout 5m
```

This produces, for client `k`:

- server `server-sts-k` / pod `server-sts-k-0`
- database `db-sts-k` / pod `db-sts-k-0`
- both labelled `client: k`

`IMAGE_TAG` is `:latest` by default (env `IMAGE_TAG`, overridable by a
`SERVER_IMAGE_TAG` repo/workflow var) — **not** `github.sha`. Image CI runs are
manual, so an arbitrary commit has no corresponding `:SHA` image; `:latest`
always points at the current server image. `image.pullPolicy=Always` pulls the
(public) image fresh on each deploy; a private registry would additionally need
an `imagePullSecrets` entry and a `ghcr-pull` secret in the namespace.

`--wait` lets the step block on rollout, but the build-medic is what actually
*fixes* a stack that would otherwise never satisfy `--wait` — so set a timeout
generous enough to let a repair land, and treat a timeout as "build-medic could
not stabilise this stack."

## Test routing

The client step addresses its dedicated server by deterministic DNS, computed
from its own matrix index — no service discovery:

```
SERVER_URL=http://server-sts-${{ matrix.client }}-0.server-sts-${{ matrix.client }}.ci-run-${{ github.run_id }}.svc.cluster.local:8000
```

It then runs its slice of the suite against that URL with `pytest-split`,
computing `group=$(( client + 1 ))` (pytest-split groups are **1-indexed**) and
`--splits "$N_CLIENTS"`. A slice with no tests (more shards than tests) exits
with pytest code `5` ("no tests collected"), which the step tolerates rather
than treating as a failure.

## Namespace lifecycle

| Stage | Action |
|---|---|
| provision | create `ci-run-<run_id>`, label for watch |
| client | `helm upgrade --install stack-k` into the namespace |
| teardown | uncordon nodes, clear Chaos Mesh CRDs, `helm uninstall` all releases, delete namespace |

Deleting the namespace removes every per-client stack at once. Because the
build-medic discovers namespaces by label selector, it stops watching the
namespace as soon as it is gone — no per-build wiring needed.

## Injection (gated on `chaos_mode`)

Injection is an **in-job step** inside the `client` job, gated on
`chaos_mode != none` **and** `matrix.client == CHAOS_TARGET` (fixed at `0`), so
exactly one client's stack is faulted while the others stay healthy. After
injecting, the step sleeps `${MEDIC_GRACE:-30}` to give the build-medic a chance
to remediate before the test slice runs. The mode selects the mechanism (see
[`chaos.md`](chaos.md) for the full catalogue and expected behaviour):

- `misconfig` — a post-deploy `kubectl` mutation of the target stack (e.g.
  `chaos/misconfig/bad-image.sh` patches a typo'd image tag; replicas 0 and a
  bad command are the other variants). The build-medic reconciles it to intent.
- `chaos-recoverable` — `chaos/node/cordon-nodes.sh` cordons **every node in the
  cluster** and deletes the target pod, so it reschedules and gets stuck
  `Pending`. **No Chaos Mesh is involved** — it is plain `kubectl cordon`. The
  build-medic's LLM tier must diagnose the cordon (via `get_nodes`) and uncordon.
- `chaos-unrecoverable` — a Chaos Mesh experiment picked at random from a pool
  of three server↔DB `NetworkChaos` faults (`network-partition`, `network-loss`,
  `network-delay`).
  The file is `sed`-templated (`__NS__` / `__CLIENT__`) and `kubectl apply`'d.
  The build-medic diagnoses "database unreachable" and escalates once to
  Rocket.Chat rather than thrashing.

Injection is scoped to the single `CHAOS_TARGET` client so the blast radius is
one slice and the contrast with the healthy stacks is clear — **with one
exception**: `chaos-recoverable` cordons every node cluster-wide (the privileged
node-remediation case), so its fault is not contained to a single `client` label.

## Open questions

- How runner pods are labelled so the build-medic can tell a mid-job runner
  from one stuck before doing work — depends on the metadata ARC puts on runner
  pods.

Runner install (ARC scale sets), the image registry (GHCR), and the test-split
mechanism (pytest-split by matrix index) are settled in
[`handoff.md`](handoff.md) and [`infra.md`](infra.md).
