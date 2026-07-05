"""In-process MCP server exposing the narrow, named Kubernetes operations to the
LLM tier. The agent never gets raw kubectl — only these auditable tools.

Read tools inform diagnosis; write tools are the only sanctioned remediations.
Write tools are gated by a can_use_tool hook in ``agent.py`` (debounce/terminal
preconditions), not here.
"""

from __future__ import annotations

import json
from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from build_medic.k8s_ops import K8sOps


def _text(payload: Any) -> dict[str, Any]:
    body = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    return {"content": [{"type": "text", "text": body}]}


def build_k8s_mcp_server(ops: K8sOps):
    """Return an McpSdkServerConfig wrapping the shared K8sOps instance."""

    @tool(
        "get_pod_status",
        "Current phase, conditions, and per-container ready/restart/waiting state.",
        {"namespace": str, "name": str},
    )
    async def get_pod_status(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.get_pod_status(args["namespace"], args["name"]))

    @tool(
        "describe_pod",
        "Pod status plus its recent event stream (the primary diagnosis signal).",
        {"namespace": str, "name": str},
    )
    async def describe_pod(args: dict[str, Any]) -> dict[str, Any]:
        return _text(
            {
                "status": ops.get_pod_status(args["namespace"], args["name"]),
                "events": ops.get_pod_events(args["namespace"], args["name"]),
            }
        )

    @tool(
        "get_pod_events",
        "The Kubernetes event stream for a pod (primary diagnosis signal).",
        {"namespace": str, "name": str},
    )
    async def get_pod_events(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.get_pod_events(args["namespace"], args["name"]))

    @tool(
        "get_pod_logs",
        "Recent container logs for a pod.",
        {"namespace": str, "name": str},
    )
    async def get_pod_logs(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.get_pod_logs(args["namespace"], args["name"]))

    @tool(
        "get_nodes",
        "List cluster nodes with their cordoned (unschedulable) and Ready state. "
        "Use this when a pod is stuck Pending/unschedulable to find which nodes "
        "are cordoned before uncordoning them.",
        {},
    )
    async def get_nodes(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.list_nodes())

    @tool(
        "reconcile_to_intent",
        "Restore a drifted StatefulSet spec (image/replicas/command) to the "
        "values its medic/* annotations declare. The preferred remediation.",
        {"namespace": str, "statefulset": str},
    )
    async def reconcile_to_intent(args: dict[str, Any]) -> dict[str, Any]:
        result = ops.reconcile_to_intent(args["namespace"], args["statefulset"])
        return _text({"drift_found": result.drift_found, "actions": result.actions})

    @tool(
        "restart_pod",
        "Delete a pod; its StatefulSet recreates the same ordinal, DNS, and PVC.",
        {"namespace": str, "name": str},
    )
    async def restart_pod(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.restart_pod(args["namespace"], args["name"]))

    @tool(
        "rollback_release",
        "Revert a stack's image drift to its declared-intent (last-good) value.",
        {"namespace": str, "statefulset": str},
    )
    async def rollback_release(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.rollback_release(args["namespace"], args["statefulset"]))

    @tool(
        "uncordon_node",
        "Clear a node cordon so Pending pods can schedule (privileged).",
        {"name": str},
    )
    async def uncordon_node(args: dict[str, Any]) -> dict[str, Any]:
        return _text(ops.uncordon_node(args["name"]))

    return create_sdk_mcp_server(
        name="k8s",
        version="0.1.0",
        tools=[
            get_pod_status,
            describe_pod,
            get_pod_events,
            get_pod_logs,
            get_nodes,
            reconcile_to_intent,
            restart_pod,
            rollback_release,
            uncordon_node,
        ],
    )
