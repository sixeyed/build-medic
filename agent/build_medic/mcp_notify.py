"""In-process MCP server holding the Rocket.Chat webhook. Separate from the k8s
server so the escalation transport is isolated from the remediation tools.
"""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from build_medic.notify import Escalation, RocketChat, post_escalation


def build_notify_mcp_server(rc: RocketChat):
    @tool(
        "rocketchat",
        "Post ONE escalation to Rocket.Chat when a stack cannot be durably "
        "fixed. Include run id, namespace, client index, stack, reason, a short "
        "events summary, remediations attempted, and a timestamp.",
        {"text": str},
    )
    async def rocketchat(args: dict[str, Any]) -> dict[str, Any]:
        result = await post_escalation(rc, Escalation(text=args["text"]))
        return {"content": [{"type": "text", "text": result}]}

    return create_sdk_mcp_server(name="notify", version="0.1.0", tools=[rocketchat])
