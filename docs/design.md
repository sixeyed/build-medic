# Build Medic — Overall Design

## Purpose

A CI/CD pipeline deploys a backend server (and its database) into Kubernetes,
then runs an integration test suite against it. Before tests can run, the
deployment has to actually become healthy — and in a shared build farm, pods
fail to start for boring, recurring reasons: a bad image reference, a memory
limit set too low, a database that comes up slowly, a cordoned node.

The **build-medic** is an autonomous agent that sits alongside the pipeline,
watches the deployment as it comes up, diagnoses pods that fail to become
ready, and applies a small set of sanctioned remediations to get the
deployment working — so the test stage starts against a healthy system instead
of failing on infrastructure noise.

The build-medic works in **two tiers**. Tier 1 is a **deterministic reconcile
playbook** that runs with no LLM call: catalogued drift — a live spec that has
drifted from the stack's declared intent — is reconciled straight back, keeping
the common cases cheap and silent. Anything novel or ambiguous is handed to
tier 2, a **Claude Agent SDK** loop (`claude-sonnet-4-6`) that diagnoses the
fault from cluster signals (events, logs, pod status, node state) and either
applies a sanctioned remediation — for example reading `get_nodes` and then
uncordoning a cordoned node — or, when it cannot durably fix the stack,
**escalates once to Rocket.Chat** via the notify tool and stops, rather than
looping. Tier 2 handles the unknowns and knows its own limits.

This document describes how the pieces fit together. Each component has its own
spec:

- [`backend.md`](backend.md) — the REST server and its database.
- [`gha-build.md`](gha-build.md) — the GitHub Actions build and test workflow.
- [`agent.md`](agent.md) — the build-medic agent itself.
- [`chaos.md`](chaos.md) — the chaos design and the four build modes.
- [`infra.md`](infra.md) — IaC for the platform and the manual GitHub setup.
- [`handoff.md`](handoff.md) — pinned decisions, contracts, and build order.

## Execution environment

Everything runs in Kubernetes. The GitHub Actions runners are themselves pods
in the cluster (via a self-hosted runner controller such as Actions Runner
Controller), so the build agents are first-class cluster workloads that can
also fail and be treated by the build-medic.

Each build run gets its own ephemeral namespace, `ci-run-<run_id>`, into which
the server stacks are deployed and which is torn down at the end of the run.
Concurrent builds are isolated by namespace.

## Sharding and per-client isolation

The test suite is split across **N client steps** (a GitHub Actions matrix).
This is deliberate fan-out, not load balancing: each client step deploys its
**own** stack — a single-pod server StatefulSet plus a single-pod database
StatefulSet — and runs its slice of the suite against that dedicated stack.

```
client_0  ->  server-sts-0-0  ->  db-sts-0-0
client_1  ->  server-sts-1-0  ->  db-sts-1-0
client_k  ->  server-sts-k-0  ->  db-sts-k-0
```

The stacks come up in parallel and have no dependency on each other, so a
wedged `server-sts-3-0` blocks only client 3's slice while every other client
keeps running. The build-medic repairs the one bad stack in place.

### Why single-pod StatefulSets

A StatefulSet (rather than a Deployment) is used even though each has one
replica, for two properties the design relies on:

1. **Deterministic identity and DNS.** `server-sts-k` always produces pod
   `server-sts-k-0` with stable address
   `server-sts-k-0.server-sts-k.<ns>.svc.cluster.local`. Client `k` computes
   its target from its own index — no service discovery.
2. **Stable storage via `volumeClaimTemplates`.** When the build-medic deletes a
   wedged pod, the StatefulSet recreates the *same* ordinal with the *same* DNS
   name and the *same* PVC. The client's fixed address keeps working and the
   database keeps its data across a repair. A Deployment would hand back a
   fresh random pod name and break both.

Every object in a stack is labelled `client: <k>` so the build-medic can attribute
a failure to a specific client and report the blast radius precisely.

## The build-medic's role and lifecycle

The build-medic is **not** a per-build resource and **not** a sidecar. It needs a
view over the whole farm — every build namespace, the runner namespace, and the
nodes — so it runs as a single, long-lived, farm-wide instance:

- One Deployment in its own namespace (`build-medic`), single replica (no
  split-brain between two agents remediating the same pod).
- Stateless: a restart rebuilds its view from a fresh watch, so Kubernetes
  restarting the pod is a non-event.
- Discovers per-build namespaces dynamically by label selector
  (`ci-run-*` / `medic/watch=true`), plus the runner namespace and nodes.

It does not fight the runner controller. For runner pods it acts conservatively
— only on pods stuck *before* doing useful work (Pending due to a cordoned
node, ImagePullBackOff, unschedulable) — and never kills a runner that is
mid-job, since that would abort the build.

## Failure modes and chaos

For the demo, failures are injected deliberately and the agent diagnoses them
from cluster signals (events, logs, pod status, node state) rather than being
told the cause. The pipeline runs **four build modes** (a `chaos_mode` workflow
input: `none | misconfig | chaos-recoverable | chaos-unrecoverable`); see
[`chaos.md`](chaos.md) for the full design.

| Build mode | How it's induced | Symptom | Tier & remediation |
|---|---|---|---|
| **Control** (`none`) | No fault, correct config | Stack reaches Ready on its own | Agent takes no write action |
| **Misconfiguration** (`misconfig`) | Post-deploy `kubectl` mutation of the live stack: typo'd image, replicas 0, or a bad command (`chaos/misconfig/*.sh`) | ImagePullBackOff / no pod / CrashLoopBackOff | **Tier 1** deterministic `reconcile_to_intent` restores the spec; recovers, no escalation |
| **Chaos — recoverable** (`chaos-recoverable`) | All nodes cordoned cluster-wide (`kubectl cordon`, `chaos/node/cordon-nodes.sh`) and the target pod forced Pending | Pod stuck Pending / `node(s) were unschedulable` | **Tier 2** LLM reads `get_nodes`, finds the cordon, `uncordon_node`s; recovers, no escalation |
| **Chaos — unrecoverable** (`chaos-unrecoverable`) | A sustained Chaos Mesh `NetworkChaos` server↔DB fault, picked at random from partition / loss / delay (`chaos/experiments/*.yaml`) | `/readyz` logs `database unreachable`; pod never Ready, no pod op fixes it | **Tier 2** LLM diagnoses the unreachable DB and escalates once to Rocket.Chat; build fails with an alert |

Pod-failure (`PodChaos`) and memory-stress (`StressChaos`) were evaluated for
the unrecoverable pool and **dropped**: a `restart_pod` lets the pod escape a
pod-failure, and a one-shot OOM self-heals — both made an "unrecoverable" run
wrongly pass. Only the sustained `NetworkChaos` faults (partition, loss,
delay) are reliably unrecoverable.

### Chaos tooling

**Chaos Mesh** supplies the runtime faults that are genuinely sustained: a
`NetworkChaos` partition, loss, or delay between a server and its database.
It is CNCF incubating and GitOps-friendly — each experiment is a versioned CRD
applied with `kubectl` (or `chaos-mesh-action`) — and the fault survives a pod
restart, so no sanctioned pod op clears it. The other Chaos Mesh primitives
(`PodChaos` pod-kill/pod-failure/container-kill, `StressChaos` memory pressure)
are **not used**: they self-heal or are escapable by a restart, which is why
they were dropped from the unrecoverable pool.

The other two modes are induced without Chaos Mesh:

- **Misconfiguration** is a **post-deploy `kubectl` mutation** of the live stack
  (`chaos/misconfig/*.sh` — `patch`/`scale`), drifting the running spec from
  what the Helm release declared. These are not chaos-tool faults; tier 1
  reconciles the live spec back to its declared intent.
- **Node cordon** is not a Chaos Mesh primitive and is driven by plain
  `kubectl cordon` scripts (`chaos/node/cordon-nodes.sh`, paired with
  `uncordon-nodes.sh` in teardown). No LitmusChaos is used — node remediation
  here is a `kubectl`-level scenario, not a declarative chaos experiment.

## Cross-cutting concerns

- **RBAC.** The build-medic needs cluster-scoped node access plus pod/StatefulSet
  access across namespaces. See [`agent.md`](agent.md) for the exact verbs.
  The privileged `nodes … patch` verb (cordon/uncordon) is cluster-wide and is
  gated behind the chart value `allowNodePatch`: when it is `false` the chart
  grants nodes only `get`/`list`/`watch`. Even with it on, the agent diagnoses a
  cordon via the `get_nodes` read tool before uncordoning — the pod event only
  says the node was unschedulable, so the cordon has to be confirmed first.
- **Cost.** Agentic remediation is bounded per episode (turn and budget caps)
  so a misdiagnosis cannot loop. See [`agent.md`](agent.md).
- **Debounce.** When N stacks deploy at once, many pods are legitimately
  not-ready while starting. The build-medic only treats a pod as "stuck" after a
  threshold or on a terminal reason (ImagePullBackOff, climbing restart count)
  — not merely "not ready yet."
- **Resource footprint.** N client stacks means N servers plus N databases per
  build; the namespace's resource use scales with shard count.

## Open questions

- Whether node remediation (cordon/uncordon) stays in scope beyond the demo,
  given the cluster-wide privilege it requires.

Cross-component decisions that were previously open — dev/target cluster,
image registry, the test-split mechanism, and the declared-intent contract —
are now settled in [`handoff.md`](handoff.md). Platform and GitHub setup is in
[`infra.md`](infra.md).
