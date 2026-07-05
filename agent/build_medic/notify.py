"""Rocket.Chat escalation transport.

Two transports, tried in order:

1. REST API (``chat.postMessage`` with ``X-Auth-Token`` / ``X-User-Id``) — a bot
   identity. Used when a token + user id are configured. This is what the home
   setup uses (the same instance the post-chat tooling talks to), reached over
   the LAN since Rocket.Chat runs on a different cluster.
2. Incoming webhook — a single secret URL. Used when only a webhook is set.

If neither is configured the escalation is logged to stdout, so the agent is
fully runnable without Rocket.Chat.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger("build-medic.notify")


@dataclass
class RocketChat:
    url: str = ""  # base URL, e.g. http://rocketchat.internal:3000
    token: str = ""  # personal access token (X-Auth-Token)
    user_id: str = ""  # user id (X-User-Id)
    channel: str = ""  # roomId (24-hex) or "#name"
    webhook_url: str = ""

    @property
    def rest_enabled(self) -> bool:
        return bool(self.url and self.token and self.user_id and self.channel)


class Escalation(dict):
    """Structured escalation payload (the contract in chaos.md)."""


def build_escalation(
    *,
    run_id: str,
    namespace: str,
    client_index: str,
    statefulset: str,
    reason: str,
    events_summary: str,
    remediations: list[str],
    timestamp: str,
    run_url: str = "",
) -> Escalation:
    headline = "build-medic could not stabilise a stack"
    attempted = ", ".join(remediations) if remediations else "none"
    run_line = f"[run `{run_id}`]({run_url})" if run_url else f"run `{run_id}`"
    text = (
        f":rotating_light: *{headline}*\n"
        f"{run_line} · ns `{namespace}` · client `{client_index}` · "
        f"stack `{statefulset}`\n"
        f"reason: {reason}\n"
        f"events: {events_summary}\n"
        f"remediations attempted: {attempted}\n"
        f"at {timestamp}"
    )
    return Escalation(text=text)


def build_resolution(
    *,
    run_id: str,
    namespace: str,
    client_index: str,
    statefulset: str,
    action_summary: str,
    timestamp: str,
    run_url: str = "",
) -> Escalation:
    """A positive note posted when the agent successfully remediates a stack."""
    headline = "build-medic remediated a stack"
    run_line = f"[run `{run_id}`]({run_url})" if run_url else f"run `{run_id}`"
    text = (
        f":white_check_mark: *{headline}*\n"
        f"{run_line} · ns `{namespace}` · client `{client_index}` · "
        f"stack `{statefulset}`\n"
        f"action: {action_summary}\n"
        f"the stack is Ready; integration tests can proceed\n"
        f"at {timestamp}"
    )
    return Escalation(text=text)


def _is_room_id(channel: str) -> bool:
    return len(channel) == 24 and all(c in "0123456789abcdef" for c in channel)


async def post_message(rc: RocketChat, payload: Escalation, *, kind: str = "escalation") -> str:
    """Post one message (escalation or resolution) via the best transport."""
    if rc.rest_enabled:
        body: dict[str, str] = {"text": payload["text"]}
        # chat.postMessage takes either roomId or channel name.
        body["roomId" if _is_room_id(rc.channel) else "channel"] = rc.channel
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{rc.url.rstrip('/')}/api/v1/chat.postMessage",
                headers={"X-Auth-Token": rc.token, "X-User-Id": rc.user_id},
                json=body,
            )
            resp.raise_for_status()
        log.info("%s posted to Rocket.Chat (REST) channel=%s", kind, rc.channel)
        return "posted to Rocket.Chat (REST)"

    if rc.webhook_url:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(rc.webhook_url, json={"text": payload["text"]})
            resp.raise_for_status()
        log.info("%s posted to Rocket.Chat (webhook)", kind)
        return "posted to Rocket.Chat (webhook)"

    log.warning("%s (no Rocket.Chat configured): %s", kind.upper(), payload["text"])
    return "logged (no Rocket.Chat configured)"


async def post_escalation(rc: RocketChat, payload: Escalation) -> str:
    return await post_message(rc, payload, kind="escalation")


async def post_resolution(rc: RocketChat, payload: Escalation) -> str:
    return await post_message(rc, payload, kind="resolution")
