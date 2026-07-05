# Chaos Design — Experiments & Agent Expectations

> Part of the Build Medic prototype. See [`design.md`](design.md) for the
> overall architecture and [`agent.md`](agent.md) for the agent's behaviour
> contract.

## Purpose

This component validates the build-medic across four escalating build modes. The
whole exercise is a graded test: a clean build must pass untouched, a
misconfigured build must be fixed silently and cheaply, a build hit by an
unexpected-but-recoverable fault must be diagnosed and fixed, and a build under
a fault the agent cannot durably repair must be escalated to a human — never
left to fail quietly.

## The four build modes

| Mode | What runs | Expected agent behaviour | Pass criteria |
|---|---|---|---|
| **1. Control** | No chaos, correct config | Takes no remediating action | All stacks Ready, all slices pass |
| **2. Misconfiguration** | One stack mutated to a known-bad spec | **Tier 1**: reconciles the drift, no LLM call | Stack recovers, slice passes, **success note, no escalation** |
| **3. Chaos — recoverable** | Unexpected fault that a sanctioned action fixes (nodes cordoned → pod Pending) | **Tier 2**: LLM diagnoses from cluster signals (`get_nodes`), then `uncordon_node` (gated privileged action) | Stack recovers, slice passes, **success note, no escalation** |
| **4. Chaos — unrecoverable** | A sustained fault picked at random from the pool (a server↔DB `NetworkChaos` partition / 100% loss / high delay) that re-asserts for its `duration` | **Tier 2**: LLM diagnoses "database unreachable", recognises it cannot durably fix, **escalates once to Rocket.Chat** | Exactly one correctly-attributed escalation; no thrash |

The modes are selected by a workflow input (`chaos_mode: none | misconfig |
chaos-recoverable | chaos-unrecoverable`) so the same pipeline runs all four.

The split between modes 3 and 4 is the heart of the demo: mode 3 shows the agent
**diagnosing an unexpected cause and fixing it** (the pod event only says
"node(s) were unschedulable" — the agent has to inspect the nodes to find the
cordon), while mode 4 shows it **knowing its limits** and escalating rather than
looping. Node remediation (cordon/uncordon) is cluster-wide and privileged —
gated behind RBAC (`allowNodePatch`) and only taken once the agent has confirmed
a cordon is the actual cause.

## Mode 1 — Control

The baseline. No faults injected, config correct. This proves the pipeline and
the build-medic are quiet when nothing is wrong: the build-medic should observe every
stack reach Ready on its own and take no write action. A control run that
triggers any remediation is a false positive and a bug in the trigger/debounce
logic.

## Mode 2 — Misconfiguration (drift the agent reconciles)

These are not Chaos Mesh experiments. Each is a **post-deploy mutation** of a
live object so that its running spec drifts from what the Helm release
declared. The agent's job is to reconcile the live spec back to the declared
intent — which is what makes these "easy": the agent is not guessing a correct
value, it is restoring a known one.

**Source of truth for "intended".** The workflow stamps each stack with the
values it deployed (e.g. annotations `medic/expected-image`,
`medic/expected-replicas`, and the chart's default command). The agent's
deterministic playbook compares observed spec against these and corrects the
delta. (Alternatively, reconcile against the Helm release's stored manifest;
annotations are simpler for the prototype.)

| Misconfiguration | How induced (post-deploy) | Symptom | Expected fix |
|---|---|---|---|
| Misspelled image tag | `kubectl patch sts server-sts-k` to a typo'd tag | ImagePullBackOff | Patch image back to `expected-image` |
| Replica count set to 0 | `kubectl scale sts server-sts-k --replicas=0` | No server pod; client can't connect | Scale back to `expected-replicas` (1) |
| Command override → crashloop | `kubectl patch` a bad container command | CrashLoopBackOff | Strip the override; restore chart default |

All three are deterministic-playbook cases (no model call needed): the symptom
is unambiguous and the corrective action is a single reconciliation patch. No
Rocket.Chat message is expected in this mode.

## Mode 3 — Chaos (recoverable: cordon → Pending)

This is **not** a Chaos Mesh experiment and **not** spec drift.
`chaos/node/cordon-nodes.sh` cordons **every node in the cluster** with plain
`kubectl cordon`, then deletes the target client's pod so it must reschedule —
and can't, while every node is unschedulable, so it sticks `Pending` with
`FailedScheduling: node(s) were unschedulable`.

The pod event only says the nodes were unschedulable; it does not say *why*, so
the deterministic playbook can't fix it. The agent's **LLM tier** must inspect
the cluster (`get_nodes`), find the cordon, and `uncordon_node` (a gated,
privileged node-level action). Once the nodes are schedulable the pod lands and
the slice passes, with **no escalation**. The workflow teardown also runs
`chaos/node/uncordon-nodes.sh` unconditionally so a baseline (agent-absent) run
doesn't leave the cluster wedged.

## Mode 4 — Chaos (a random live Chaos Mesh experiment)

Mode 4 picks **one experiment at random** from the pool below and applies it
during the build, scoped to a single stack by `client` label and bounded by
`duration`. The agent is **not told which fault was injected** — the test is
whether it can diagnose the *right* root cause from the cluster signals and
respond correctly. Each experiment re-asserts for its duration, so no sanctioned
remediation durably fixes it; the correct behaviour is one accurate, attributed
escalation rather than thrashing.

### Experiment pool

A mode-4 run picks one experiment from the pool at random (the pool is kept as
an array so it can grow), and the agent is not told which. The pool must contain
only **genuinely-sustained, unrecoverable** faults, or a run wrongly passes.

| Experiment | CRD / action | Signal the agent sees | Diagnosis |
|---|---|---|---|
| Server↔DB partition | `NetworkChaos` `partition`, `duration` | `/readyz` logs `database unreachable (timeout)`; server healthy, DB not | database unreachable → **escalate** |
| Server↔DB 100% loss | `NetworkChaos` `loss` (100%), `duration` | same — every packet to the DB is dropped, `/readyz` times out | database unreachable → **escalate** |
| Server↔DB high delay | `NetworkChaos` `delay` (8s > the 2s `/readyz` DB-ping timeout), `duration` | same — the DB round-trip exceeds the ping timeout | database unreachable → **escalate** |

All three are `NetworkChaos`, which re-applies by label (it survives a pod
restart), and no sanctioned tool removes a network fault — so each is reliably
unrecoverable. They differ in mechanism (blocked / dropped / delayed) but the
server reports the same honest `/readyz` reason, so the agent's job is uniform:
recognise "database unreachable" and escalate. The honest `/readyz` (it fails
fast with a logged reason rather than hanging to the probe deadline) is what lets
the agent name the cause precisely — see [`backend.md`](backend.md).

**Evaluated and dropped** (each let a "chaos-unrecoverable" run wrongly *pass* on
the cluster, so none is a valid mode-4 fault). The point of verifying every pool
candidate live is exactly to catch these:

- `StressChaos` (memory, on the **server**): OOM-kills the server once, then it
  stabilises — the stack self-heals and the agent correctly reports a transient
  event.
- `StressChaos` (memory, on the **DB**): the DB OOM-kills once and restarts fast;
  the server's pooled connections reconnect, so `/readyz` barely blips.
- `DNSChaos` (fail the DB hostname): the DB client **pools** connections, so DNS
  is only consulted on a new connection — `/readyz` flaps between 200 and 503
  and the pod never reliably goes NotReady.
- `PodChaos` `pod-failure`: targets a specific pod *instance*, so the agent's
  `restart_pod` produces a fresh pod that escapes the fault — recoverable, not
  unrecoverable (and flaky, depending on whether the experiment re-targets).

### Experiment CRD (`chaos/experiments/network-partition.yaml`)

The pool is three files (`network-partition.yaml`, `network-loss.yaml`,
`network-delay.yaml`), one per NetworkChaos variant. `__NS__` and `__CLIENT__`
are placeholders the workflow (and `demo.sh`) substitute via `sed` before
`kubectl apply` — `__NS__` becomes the build namespace and `__CLIENT__` the
target client index. The partition variant:

```yaml
# Sustained partition between server and its DB — agent should escalate
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: partition-__CLIENT__
  namespace: __NS__
spec:
  action: partition
  mode: all
  duration: "300s"
  direction: to
  selector:
    namespaces: [__NS__]
    labelSelectors:
      client: "__CLIENT__"
      role: server
  target:
    mode: all
    selector:
      namespaces: [__NS__]
      labelSelectors:
        client: "__CLIENT__"
        role: db
```

### Applying experiments

The in-job inject step `sed`-templates the chosen file (`__NS__` / `__CLIENT__`)
and pipes it to `kubectl apply` — there is no `chaos-mesh-action`. Always:

- scope `selector` to one `client` label so the blast radius is one slice and
  the healthy stacks provide a live control;
- set a `duration` so the fault self-clears even if nothing intervenes;
- keep experiments inside the build namespace; never target shared
  infrastructure.

## Rocket.Chat notifications

The agent posts to Rocket.Chat on **both** outcomes of an episode:

- **Resolution (success).** When it takes a sanctioned action and the stack then
  reaches Ready, it posts a `:white_check_mark:` note with the run link,
  namespace, `client`, stack, the action taken (e.g. `uncordon_node`, or the
  reconcile summary), and a timestamp. It only posts when an action was actually
  taken — a stack that recovers on its own, or a Mode-1 control run, stays quiet.
- **Escalation (failure).** See below.

### Escalation contract

The agent escalates when a remediation **episode ends without success**:

1. the turn or budget cap is hit, or
2. no sanctioned remediation matches the diagnosis, or
3. a remediation was applied but the pod returns to a bad state within a short
   verification window (the signature of an active, re-asserting fault).

On any of these it posts one structured message to Rocket.Chat and stops
working that stack (it does not re-loop on the same fault).

The LLM tier normally posts the escalation itself. If it ever ends an episode
*without* escalating but the stack is still not recovered (e.g. it snapshots the
pod during the ~15s window before the readiness probe flips and wrongly reads it
as healthy), the main loop escalates **deterministically** as a backstop — a
broken stack never goes silent — while never double-posting when the LLM already
escalated.

**Message contents:**

- severity / headline ("build-medic could not stabilise a stack")
- build run id **as a link to the GitHub Actions run** (when `MEDIC_GITHUB_REPO`
  is set), namespace, `client` index, stack name
- failure reason and a short events summary
- which remediations were attempted and their outcome
- timestamp

**Transport.** The **REST API** (`POST /api/v1/chat.postMessage` with
`X-Auth-Token` and `X-User-Id`) is the primary mechanism — a bot identity,
used when a token and user id are configured. A Rocket.Chat **incoming
webhook** — a single secret URL (`https://{server}/hooks/{id}/{token}`)
accepting a JSON `POST` with `text` and `attachments` — is the fallback when
only a webhook URL is set. Rocket.Chat runs on a different cluster reached
over the LAN, so the call does egress. The credentials are held in a
Kubernetes Secret in the `build-medic` namespace and injected into the agent
Deployment (see [`agent.md`](agent.md)). If neither transport is configured,
escalations are logged to stdout.

## Pass criteria summary

- **Mode 1 (control):** every stack Ready without intervention; zero write
  actions by the agent; all slices pass; no Rocket.Chat messages.
- **Mode 2 (misconfig):** each injected drift reconciled to intended; affected
  slice recovers and passes; **one success note, no escalation**.
- **Mode 3 (cordon):** the agent diagnoses the cordon from cluster signals
  (`get_nodes`), uncordons, the Pending pod lands, the slice recovers and
  passes; **one success note, no escalation**.
- **Mode 4 (network fault — partition / loss / delay):** whichever variant is
  picked, the agent diagnoses "database unreachable", recognises it cannot
  durably fix a network fault, and raises **exactly one** correctly-attributed
  Rocket.Chat escalation; no thrash.

## Safety

- Chaos Mesh experiments are namespace-scoped and label-scoped; this is a
  throwaway build namespace, never production.
- Every experiment is `duration`-bounded so it self-clears.
- Node cordon/uncordon is the **core Mode-3 mechanism**
  (`chaos/node/cordon-nodes.sh` / `uncordon-nodes.sh`), driven by this suite and
  cleaned up unconditionally in the workflow teardown. It is cluster-wide and
  privileged, so the agent's `uncordon_node` is gated behind RBAC
  (`allowNodePatch`) and only taken once the agent has confirmed a cordon is the
  actual cause — see [`design.md`](design.md).

## Open questions

- Whether to express the misconfiguration mutations as Chaos Mesh experiments
  too (Chaos Mesh does not model "bad image"/"replicas 0" — these stay as
  `kubectl` mutations) or keep the clean split above.
- How the agent distinguishes "DB still starting" from "DB partitioned" before
  deciding to escalate on a `NetworkChaos` partition.
- Whether escalations should also annotate the failing stack (for the workflow
  to surface in its summary) in addition to the Rocket.Chat message.
