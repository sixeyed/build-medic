# Build Medic Agent — Component Spec

> Part of the Build Medic prototype. See [`design.md`](design.md) for the
> overall architecture and [`chaos.md`](chaos.md) for the failure catalogue and
> the build modes this agent's behaviour is graded against.

## Role

A single, autonomous agent that watches the build farm, diagnoses pods that
fail to become ready, and applies a narrow set of sanctioned remediations to
get a deployment healthy before its tests run. It is the "build-medic": it does
not run tests and does not deploy stacks — it keeps the stacks that the
workflow deploys on their feet.

## Runtime: Claude Agent SDK

The agent loop is built on the **Claude Agent SDK** (`claude-agent-sdk`,
Python >=3.12 per `pyproject.toml`). The SDK provides the agent loop, tool
execution, and context management, so the code consumes a stream of messages
rather than hand-rolling the observe → decide → act cycle.

- Docs: <https://platform.claude.com/docs/en/agent-sdk/overview>
- Python reference: <https://platform.claude.com/docs/en/agent-sdk/python>

```python
import anyio
from claude_agent_sdk import query, ClaudeAgentOptions

options = ClaudeAgentOptions(
    system_prompt=(
        "You are a build-medic. A Kubernetes stack is coming up before its "
        "integration tests run. Diagnose pods that fail to become ready using "
        "the read-only tools, then apply only the sanctioned remediation tools.\n\n"
        "Diagnose from the signals, do not assume the cause:\n"
        "- ImagePullBackOff / CrashLoopBackOff / wrong replicas → spec drift; "
        "reconcile_to_intent, then restart_pod if the running pod still needs to "
        "adopt the corrected spec.\n"
        "- Pod stuck Pending / 'FailedScheduling' → call get_nodes to see which "
        "nodes are cordoned (unschedulable), then uncordon_node each one so the "
        "pod can schedule (privileged — only once a cordon is the confirmed cause).\n"
        "- A fault that re-asserts immediately after you act cannot be durably "
        "fixed by you.\n\n"
        "Prefer reconciling a drifted spec back to the stack's declared intent. If "
        "you cannot durably fix the stack within the budget — or a fault keeps "
        "re-asserting after you act — escalate once via the notify rocketchat tool "
        "with a clear summary and stop working that stack."
    ),
    allowed_tools=[
        "mcp__k8s__get_pod_status",
        "mcp__k8s__describe_pod",
        "mcp__k8s__get_pod_events",
        "mcp__k8s__get_pod_logs",
        "mcp__k8s__get_nodes",
        "mcp__k8s__reconcile_to_intent",
        "mcp__k8s__restart_pod",
        "mcp__k8s__rollback_release",
        "mcp__k8s__uncordon_node",
        "mcp__notify__rocketchat",
    ],
    # Built-in Claude Code tools are disallowed and the host's settings/skills
    # are not loaded, so the agent acts ONLY through its MCP tools (see below).
    disallowed_tools=[
        "Bash", "Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep",
        "WebFetch", "WebSearch", "Task", "TodoWrite", "Skill", "ToolSearch",
    ],
    setting_sources=[],            # don't load host CLAUDE.md / skills / settings
    mcp_servers={"k8s": {...}},   # narrow remediation server (see below)
    permission_mode="default",     # writes pass through a can_use_tool audit hook
    can_use_tool=gate_writes,      # logs every write; a hook requires streaming input
    max_turns=12,
    max_budget_usd=0.50,           # ~£0.40; the cap is denominated in US dollars
    model="claude-sonnet-4-6",     # MEDIC_MODEL; passed to ClaudeAgentOptions(model=…)
)

async def remediate(namespace: str, label_selector: str):
    prompt = (
        f"Pods matching {label_selector} in {namespace} are not becoming "
        f"ready. Diagnose and, if it matches a sanctioned remediation, fix it."
    )
    # The SDK requires STREAMING input — an async iterable, not a plain string —
    # whenever a can_use_tool hook is set, so the prompt is yielded from a small
    # async generator (`_prompt_stream`) rather than passed as a string.
    async for message in query(prompt=prompt_stream(prompt), options=options):
        ...  # log each message to the audit stream
```

Authentication uses `ANTHROPIC_API_KEY`. Claude.ai login / rate limits are not
permitted for third-party products built on the SDK. If inference must stay
inside your own boundary, the SDK can target Bedrock or Vertex
(`CLAUDE_CODE_USE_VERTEX=1`) instead of the public API. The model defaults to
`claude-sonnet-4-6` (overridable via `MEDIC_MODEL`).

Everything else is environment-configured (12-factor):

- **Loop / caps:** `MEDIC_NAMESPACE_LABEL`, `MEDIC_RUNNER_NAMESPACE`,
  `MEDIC_POLL_INTERVAL_S`, `MEDIC_DEBOUNCE_S`, `MEDIC_VERIFY_WINDOW_S`,
  `MEDIC_MAX_CONCURRENCY`, `MEDIC_MAX_TURNS`, `MEDIC_MAX_BUDGET_USD`,
  `MEDIC_MODEL`, `MEDIC_RUN_ID`, `MEDIC_GITHUB_REPO`.
- **Rocket.Chat (REST, preferred):** `ROCKETCHAT_URL`, `ROCKETCHAT_TOKEN`,
  `ROCKETCHAT_USER_ID`, `ROCKETCHAT_CHANNEL`; with `ROCKETCHAT_WEBHOOK_URL` as
  the fallback transport.

`MEDIC_RUN_ID` is only a fallback: the run id used in escalations is derived
from the build namespace (`ci-run-<id>`) via `config.run_id_for`, since the
provision step names the namespace after the run. When `MEDIC_GITHUB_REPO`
(`owner/repo`) is set, `config.run_url_for` turns that run id into a link to the
GitHub Actions run, which the escalation includes as a clickable link.

## Deployment

- A single Deployment in its own namespace (`build-medic`), **one replica**.
  A second replica would mean two agents remediating the same pod — no leader
  election in the prototype, so keep it to one.
- **Stateless.** The agent holds no durable state; on restart it rebuilds its
  view from a fresh sweep of the watched namespaces. Kubernetes restarting the
  pod is a non-event.
- Its own ServiceAccount, bound to the ClusterRole below.
- A Kubernetes Secret in the `build-medic` namespace holding the Rocket.Chat
  REST credentials (`ROCKETCHAT_URL` / `ROCKETCHAT_TOKEN` / `ROCKETCHAT_USER_ID`
  / `ROCKETCHAT_CHANNEL`), with `ROCKETCHAT_WEBHOOK_URL` as a fallback, injected
  into the Deployment for the `notify_rocketchat` tool. No Rocket.Chat
  credentials live in the agent image or in any build namespace.

## Watch and trigger model

The agent runs a **poll loop**, not an informer (an informer/watch is the
production upgrade — identical observable behaviour, more to get right):

- A reconcile loop sweeps the watched namespaces every `MEDIC_POLL_INTERVAL_S`
  (default 5s) — namespaces selected by label (`medic/watch=true`, plus the
  runner namespace). Each sweep evaluates per-StatefulSet health (server
  StatefulSets, selected by `role=server`). Nodes are not watched; they are read
  on demand via `get_nodes` when a pod is unschedulable.
- A stack that stays unhealthy **past a per-stack debounce window**, or hits a
  terminal reason (ImagePullBackOff, OOMKilled, climbing restart count),
  triggers a remediation episode scoped to that stack's `client` label.
- Debounce is essential: when N stacks deploy at once, many pods are
  legitimately not-ready while starting. Acting immediately would pile
  remediation onto pods that were going to come up fine.
- Concurrency is capped (a small worker pool / semaphore) so the agent works a
  bounded number of episodes at once and total cost stays predictable.

## Decision model

Two tiers, so the model is only invoked where it adds value:

1. **Deterministic playbook** handles the unambiguous catalogued cases cheaply,
   with no LLM call. Most importantly, it reconciles a drifted live spec back to
   the stack's declared intent (bad image tag → correct image; replicas 0 →
   declared replicas; bad command override → chart default). See
   [`chaos.md`](chaos.md) for the misconfiguration catalogue.
2. **LLM diagnosis** handles the novel or ambiguous cases: the SDK loop reads
   events and logs, works back to a cause, and either applies a sanctioned
   remediation or — if it cannot durably fix the stack — escalates to a human
   (see below).

## Build modes and expected behaviour

The agent is graded against the four build modes defined in
[`chaos.md`](chaos.md). Its expected behaviour in each:

- **Control (no chaos).** Observe every stack reach Ready on its own and take
  **no write action**. Any remediation here is a false positive and indicates a
  trigger/debounce bug.
- **Misconfiguration.** Detect the drift and reconcile to intent via the
  deterministic playbook — a single corrective action per stack, **no
  escalation**. These are the "easy" fixes.
- **Chaos — recoverable.** Diagnose an unexpected fault that a sanctioned action
  fixes. The shipped case is a node cordon: the pod is stuck `Pending` with only
  `FailedScheduling: node(s) were unschedulable`, so the LLM tier inspects the
  cluster with `get_nodes`, finds the cordon, and `uncordon_node`s — a single
  corrective action, **no escalation**.
- **Chaos — unrecoverable.** A sustained fault that re-asserts for its `duration`
  (the shipped experiment is a server↔DB `NetworkChaos` partition). No sanctioned
  remediation removes it, so any action is immediately undone — recognise that
  and **escalate to Rocket.Chat exactly once** rather than thrash.

### Rocket.Chat notifications

On a **successful** remediation — an action was taken and the stack then reached
Ready — the agent posts a `:white_check_mark:` resolution note (run link,
namespace, `client`, stack, the action taken, timestamp). It stays quiet when it
took no action (a self-healed stack, or a control run).

The agent **escalates** when a remediation **episode ends without success**:

1. the turn or budget cap is hit, or
2. no sanctioned remediation matches the diagnosis, or
3. a remediation was applied but the pod returns to a bad state within the
   verification window (the signature of an active, re-asserting fault).

On any of these it calls `notify_rocketchat` **once** with the run id (linked to
the Actions run when `MEDIC_GITHUB_REPO` is set), namespace, `client` index,
stack name, failure reason, a short events summary, the remediations attempted,
and a timestamp — then stops working that stack (it does not re-loop on the same
fault). If the LLM ends an episode without escalating but the stack is still
broken, the reconcile loop escalates deterministically as a backstop (no
double-post). The full escalation contract and message shape live in
[`chaos.md`](chaos.md).

Transport prefers the Rocket.Chat **REST API** (`chat.postMessage` with
`X-Auth-Token` / `X-User-Id`, a bot identity), used whenever a token, user id,
and channel are configured; it **falls back** to a Rocket.Chat **incoming
webhook** when only a webhook URL is set (and logs the escalation to stdout if
neither is configured). The credentials are held in a Kubernetes Secret in the
`build-medic` namespace and injected into the agent Deployment (see Deployment).
Rocket.Chat runs on a **different cluster**, reached over the **LAN** —
`ROCKETCHAT_URL` is a LAN address, not in-cluster Service DNS — so this
escalation does egress the agent's cluster.

## Remediation tools (narrow MCP server)

The agent never gets raw `kubectl`. A small in-process MCP server holds the
Kubernetes client and exposes named, auditable operations only. A separate
`notify` server holds the Rocket.Chat webhook:

| Tool | Kind | Purpose |
|---|---|---|
| `get_pod_status` | read | current phase/conditions |
| `describe_pod` | read | spec + recent events |
| `get_pod_events` | read | event stream (primary diagnosis signal) |
| `get_pod_logs` | read | container logs |
| `get_nodes` | read | list nodes with cordoned (unschedulable) / Ready state — read before `uncordon_node` when a pod is Pending/unschedulable |
| `reconcile_to_intent` | write | restore a drifted field (image / replicas / command) to declared intent |
| `restart_pod` | write | delete pod; StatefulSet recreates same identity |
| `rollback_release` | write | collapses onto `reconcile_to_intent`'s image path (reverts image drift via the `medic/expected-image` annotation) — not a Helm rollback; kept as a named tool for the LLM's vocabulary |
| `uncordon_node` | write | clear a cordon (privileged — see RBAC) |
| `notify_rocketchat` | escalate | post one escalation to Rocket.Chat when a stack can't be fixed |

The write tools are deliberately few and high-level. "Kill a pod" is
`restart_pod`, which deletes the pod and lets the StatefulSet bring back the
same ordinal, DNS, and PVC — so a repair does not break the client's fixed
address.

## Scope and RBAC

The agent needs cluster-scoped node access plus pod/StatefulSet access across
namespaces (build namespaces appear and vanish dynamically, and it also watches
the runner namespace). A ClusterRole bound cluster-wide, with narrow verbs:

- `nodes` — `get, list, watch, patch`
  *(`patch` = cordon/uncordon; privileged and cluster-wide — gate hard or drop
  outside the demo cluster.)*
- `pods`, `pods/log` — `get, list, watch`; plus `delete` on `pods`
- `events` — `get, list, watch`
- `statefulsets`, `deployments` — `get, list, watch, patch`

What it acts on is constrained by the agent's own label-selector watch filters,
not by RBAC. For tighter least-privilege you can instead bind the ClusterRole
via RoleBindings into just the runner namespace and each build namespace as it
is created — at the cost of a hook in the provision step.

### Not fighting the runner controller

For runner pods, the agent acts only on pods stuck *before* doing useful work
(Pending on a cordoned node, ImagePullBackOff, unschedulable). It never deletes
a runner that is mid-job — that would abort the build. Detecting "mid-job"
relies on the runner controller's labels/annotations; see
[`gha-build.md`](gha-build.md).

## Bounding and safety

- **Turn cap** (`max_turns`) and **budget cap** (`max_budget_usd`) per episode,
  so a misdiagnosis cannot loop. The budget cap is in US dollars; a
  `max_budget_usd=0.50` cap is roughly **£0.40** at current rates.
- **Write-tool hook.** A `can_use_tool` hook fires on every write tool, but it
  does **not** enforce preconditions — it logs the call (the audit record) and
  returns Allow. The debounce / terminal-reason precondition is enforced
  **upstream**, in the reconcile loop: an LLM episode is only started once a
  stack has been stuck past the debounce window, so by the time a write tool
  runs the precondition already holds.
- **Audit.** Every episode logs the full message stream (diagnosis, tool
  calls, results, outcome) so a repair is explainable after the fact.

## Open questions

- Whether the MCP remediation server is in-process (stdio) or a separate
  service. In-process is simplest for a single instance.
- HA later: if a single replica is not acceptable, add leader election so only
  the leader remediates.
- Whether `rollback_release` is needed at all for the demo, given that
  `reconcile_to_intent` plus the `medic/expected-image` annotation already
  cover the misconfiguration cases (see [`handoff.md`](handoff.md) for the
  annotation contract).
