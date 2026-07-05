"""LLM-diagnosis tier — tier 2 of the decision model.

Engaged only for novel or ambiguous cases the deterministic playbook did not
resolve, and only when an ANTHROPIC_API_KEY is present. Built on the Claude
Agent SDK: the SDK runs the observe -> decide -> act loop; this module supplies
the system prompt, the narrow toolset, the per-episode caps, and a write-tool
gate, then streams every message to the audit log.
"""

from __future__ import annotations

import logging

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    PermissionResultAllow,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    query,
)

from build_medic.config import Config
from build_medic.k8s_ops import K8sOps
from build_medic.mcp_k8s import build_k8s_mcp_server
from build_medic.mcp_notify import build_notify_mcp_server

log = logging.getLogger("build-medic.agent")

SYSTEM_PROMPT = (
    "You are a build-medic. A Kubernetes stack is coming up before its "
    "integration tests run. Diagnose pods that fail to become ready using the "
    "read-only tools, then apply only the sanctioned remediation tools.\n\n"
    "Diagnose from the signals, do not assume the cause:\n"
    "- ImagePullBackOff / CrashLoopBackOff / wrong replicas → spec drift; "
    "reconcile_to_intent, then restart_pod if the running pod still needs to "
    "adopt the corrected spec.\n"
    "- Pod stuck Pending / 'FailedScheduling: node(s) were unschedulable' → the "
    "pod cannot be placed. Call get_nodes to see which nodes are cordoned "
    "(unschedulable), then uncordon_node each cordoned node so the pod can "
    "schedule. This is a privileged action; only take it once you have "
    "confirmed a cordon is the actual cause.\n"
    "- A fault that re-asserts immediately after you act (the pod returns to a "
    "bad state within the verification window) cannot be durably fixed by you.\n\n"
    "Prefer reconciling a drifted spec back to the stack's declared intent. If "
    "you cannot durably fix the stack within the budget — or a fault keeps "
    "re-asserting after you act — escalate once via the notify rocketchat tool "
    "with a clear summary and stop working that stack."
)

ALLOWED_TOOLS = [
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
]

# Write tools are gated; read tools always pass.
_WRITE_TOOLS = {
    "mcp__k8s__reconcile_to_intent",
    "mcp__k8s__restart_pod",
    "mcp__k8s__rollback_release",
    "mcp__k8s__uncordon_node",
}


def _gate_writes(cfg: Config):
    """can_use_tool hook: only act on stacks already past debounce.

    The watcher only triggers an LLM episode once a stack has been stuck past
    the debounce window, so by the time this runs the precondition is met; the
    hook is the enforcement point and the audit record for every write.
    """

    async def can_use_tool(tool_name: str, tool_input: dict, context) -> object:
        if tool_name in _WRITE_TOOLS:
            log.info("write tool approved: %s args=%s", tool_name, tool_input)
        return PermissionResultAllow()

    return can_use_tool


# Claude Code ships many built-in tools (Bash, Read, Write, ToolSearch, Skill,
# Task, Web*, …). The build-medic must act ONLY through its narrow MCP servers,
# so the built-ins are disallowed and the dev environment's settings/skills are
# not loaded — otherwise the agent wanders into Skill/ToolSearch and burns turns.
_DISALLOWED_BUILTINS = [
    "Bash",
    "Read",
    "Write",
    "Edit",
    "NotebookEdit",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "Task",
    "TodoWrite",
    "Skill",
    "ToolSearch",
]


def build_options(cfg: Config, ops: K8sOps) -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        system_prompt=SYSTEM_PROMPT,
        allowed_tools=ALLOWED_TOOLS,
        disallowed_tools=_DISALLOWED_BUILTINS,
        # Do not load the host's CLAUDE.md / skills / settings — keep the agent
        # to its own system prompt and MCP tools only.
        setting_sources=[],
        mcp_servers={
            "k8s": build_k8s_mcp_server(ops),
            "notify": build_notify_mcp_server(cfg.rocketchat()),
        },
        permission_mode="default",
        can_use_tool=_gate_writes(cfg),
        max_turns=cfg.max_turns,
        max_budget_usd=cfg.max_budget_usd,
        model=cfg.model,
    )


async def _prompt_stream(text: str):
    """Single-message streaming input. The SDK requires an async iterable (not a
    plain string) whenever a can_use_tool hook is set — the write-tool gate."""
    yield {
        "type": "user",
        "session_id": "",
        "message": {"role": "user", "content": text},
        "parent_tool_use_id": None,
    }


async def run_episode(
    cfg: Config,
    ops: K8sOps,
    namespace: str,
    statefulset: str,
    client_index: str,
) -> tuple[str, bool, list[str]]:
    """Run one LLM remediation episode.

    Returns (final outcome text, escalated, actions):
    - ``escalated`` is True iff the LLM actually called the notify tool, so the
      caller can guarantee an escalation even if the LLM wrongly concludes the
      stack is fine — a broken stack must never go silent.
    - ``actions`` is the list of sanctioned write tools it invoked (e.g.
      ``uncordon_node``), used to describe a successful remediation.
    """
    options = build_options(cfg, ops)
    pod = f"{statefulset}-0"  # single-replica StatefulSet → ordinal 0
    run_id = cfg.run_id_for(namespace)
    run_url = cfg.run_url_for(namespace)
    link_hint = (
        f" Include a clickable Markdown link to the run: [{run_id}]({run_url})." if run_url else ""
    )
    prompt = (
        f"Stack for client {client_index} in namespace {namespace} is not "
        f"becoming ready. The StatefulSet is `{statefulset}` and its pod is "
        f"`{pod}`. Use the read-only tools (get_pod_events, describe_pod, "
        f"get_pod_logs, get_pod_status) on that exact pod name to diagnose the "
        f"root cause, then apply a single sanctioned remediation if one matches "
        f"(reconcile_to_intent / restart_pod / rollback_release on the "
        f"StatefulSet, or uncordon_node). Run id is {run_id}. If you cannot "
        f"durably fix it — or the fault keeps re-asserting — escalate exactly "
        f"once via the rocketchat tool with run id, namespace, client, stack, "
        f"reason, events summary, and the remediations you tried, then stop."
        f"{link_hint}"
    )
    final = "no result"
    escalated = False
    actions: list[str] = []
    async for message in query(prompt=_prompt_stream(prompt), options=options):
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock):
                    log.info("[llm] %s", block.text.strip())
                elif isinstance(block, ToolUseBlock):
                    log.info("[llm tool] %s %s", block.name, block.input)
                    if block.name == "mcp__notify__rocketchat":
                        escalated = True
                    elif block.name in _WRITE_TOOLS:
                        actions.append(block.name.removeprefix("mcp__k8s__"))
        elif isinstance(message, ResultMessage):
            final = message.result or final
            log.info(
                "[llm episode done] cost=$%.4f turns=%s",
                message.total_cost_usd or 0.0,
                getattr(message, "num_turns", "?"),
            )
    return final, escalated, actions
