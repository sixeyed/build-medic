"""Build Medic entrypoint — the farm-wide reconcile loop.

A single long-lived instance. It sweeps the watched namespaces, debounces
not-yet-ready stacks, and for each stack that is genuinely stuck runs a bounded
remediation episode:

    tier 1  deterministic playbook (reconcile drift to intent) — no LLM
    tier 2  LLM diagnosis (Agent SDK) — only if a key is set and tier 1 passed
    else    escalate once to Rocket.Chat

A poll loop with per-stack debounce is used rather than a raw informer:
identical observable behaviour, far simpler to get right for the prototype.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

from build_medic import agent as llm_agent
from build_medic.config import Config
from build_medic.k8s_ops import K8sOps, load_kube
from build_medic.notify import (
    build_escalation,
    build_resolution,
    post_escalation,
    post_resolution,
)
from build_medic.playbook import diagnose_and_reconcile

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("build-medic")


class Reconciler:
    def __init__(self, cfg: Config, ops: K8sOps) -> None:
        self.cfg = cfg
        self.ops = ops
        self._unhealthy_since: dict[str, float] = {}
        self._in_flight: set[str] = set()
        # Stacks already escalated. The contract is to escalate ONCE per fault
        # and stop working that stack — not re-loop while the fault persists. A
        # stack is cleared from here only when it recovers, so the next fault on
        # the same stack escalates afresh.
        self._escalated: set[str] = set()
        self._sem = asyncio.Semaphore(cfg.max_concurrent_episodes)

    async def sweep_once(self) -> None:
        namespaces = await asyncio.to_thread(
            self.ops.list_watched_namespaces,
            self.cfg.namespace_watch_label,
            self.cfg.runner_namespace,
        )
        for ns in namespaces:
            stses = await asyncio.to_thread(self.ops.list_server_statefulsets, ns)
            for sts in stses:
                health = self.ops.stack_health(sts)
                key = f"{health.namespace}/{health.statefulset}"

                if health.ready:
                    self._unhealthy_since.pop(key, None)
                    self._escalated.discard(key)  # recovered — a future fault may escalate
                    continue

                now = time.monotonic()
                first = self._unhealthy_since.setdefault(key, now)
                stuck_for = now - first
                terminal = bool(health.pod_reason)

                # Already escalated this fault — stop working the stack until it
                # recovers, rather than re-escalating every sweep.
                if key in self._in_flight or key in self._escalated:
                    continue
                if terminal or stuck_for >= self.cfg.debounce_s:
                    log.info(
                        "stack %s stuck (%s, %.0fs) — starting episode",
                        key,
                        health.reason,
                        stuck_for,
                    )
                    self._in_flight.add(key)
                    asyncio.create_task(self._episode(key, health))

    async def _episode(self, key: str, health) -> None:
        async with self._sem:
            remediations: list[str] = []
            try:
                outcome = await asyncio.to_thread(diagnose_and_reconcile, self.ops, health)
                remediations.extend(outcome.actions)
                log.info("[playbook] %s -> %s", key, outcome.summary)

                if outcome.handled:
                    if await self._verify_recovery(health):
                        log.info("stack %s recovered after reconcile", key)
                        await self._notify_resolution(health, remediations)
                        return
                    # Reconcile applied but the fault re-asserted → escalate.
                    log.warning("stack %s did not recover after reconcile", key)
                    await self._escalate(health, remediations)
                    return

                if outcome.needs_llm and self.cfg.llm_enabled:
                    # Tier 2: the LLM diagnoses, applies a sanctioned remediation,
                    # and — if it cannot durably fix the stack — escalates once via
                    # the notify tool itself. If it DID escalate, the main loop
                    # must not double-post; but if it did not (e.g. it wrongly
                    # concluded the stack was healthy) and the stack is still bad,
                    # the main loop escalates deterministically so a broken stack
                    # never goes silent.
                    result, llm_escalated, llm_actions = await llm_agent.run_episode(
                        self.cfg,
                        self.ops,
                        health.namespace,
                        health.statefulset,
                        health.client_index,
                    )
                    log.info("[llm] %s -> %s", key, result)
                    if await self._verify_recovery(health):
                        log.info("stack %s recovered after LLM episode", key)
                        await self._notify_resolution(health, llm_actions)
                    elif llm_escalated:
                        log.warning("stack %s not recovered; LLM escalated", key)
                        self._escalated.add(key)  # stop re-looping this fault
                    else:
                        log.warning(
                            "stack %s not recovered and LLM did not escalate — "
                            "escalating deterministically",
                            key,
                        )
                        await self._escalate(health, remediations)
                    return

                # No drift and no LLM tier available → deterministic escalation.
                await self._escalate(health, remediations)
            except Exception:  # noqa: BLE001 — an episode must never kill the loop
                log.exception("episode for %s failed", key)
            finally:
                self._in_flight.discard(key)
                # Clear debounce so a still-bad stack is re-evaluated freshly,
                # but it will not re-escalate until it goes bad again.
                self._unhealthy_since.pop(key, None)

    async def _verify_recovery(self, health) -> bool:
        """Poll the stack for recovery within the verify window."""
        deadline = time.monotonic() + self.cfg.verify_window_s
        while time.monotonic() < deadline:
            await asyncio.sleep(self.cfg.poll_interval_s)
            try:
                sts = await asyncio.to_thread(
                    self.ops.apps.read_namespaced_stateful_set,
                    health.statefulset,
                    health.namespace,
                )
            except Exception:  # noqa: BLE001
                continue
            if self.ops.stack_health(sts).ready:
                return True
        return False

    async def _notify_resolution(self, health, actions: list[str]) -> None:
        """Post a success note when the agent actually remediated the stack.

        Only posts if a sanctioned action was taken — a stack that recovered on
        its own (no action) is not the agent's doing, so it stays quiet.
        """
        if not actions:
            return
        payload = build_resolution(
            run_id=self.cfg.run_id_for(health.namespace),
            run_url=self.cfg.run_url_for(health.namespace),
            namespace=health.namespace,
            client_index=health.client_index,
            statefulset=health.statefulset,
            action_summary=", ".join(actions),
            timestamp=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        )
        result = await post_resolution(self.cfg.rocketchat(), payload)
        log.info("resolution posted for %s: %s", health.statefulset, result)

    async def _escalate(self, health, remediations: list[str]) -> None:
        events = ""
        pods = await asyncio.to_thread(
            self.ops._pods_for_client, health.namespace, health.client_index, "server"
        )
        if pods:
            ev = await asyncio.to_thread(
                self.ops.get_pod_events, health.namespace, pods[0].metadata.name
            )
            events = "; ".join(ev[-5:])
        payload = build_escalation(
            run_id=self.cfg.run_id_for(health.namespace),
            run_url=self.cfg.run_url_for(health.namespace),
            namespace=health.namespace,
            client_index=health.client_index,
            statefulset=health.statefulset,
            reason=health.reason,
            events_summary=events or "(none)",
            remediations=remediations,
            timestamp=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        )
        result = await post_escalation(self.cfg.rocketchat(), payload)
        self._escalated.add(f"{health.namespace}/{health.statefulset}")
        log.warning("escalated stack %s/%s: %s", health.namespace, health.statefulset, result)

    async def run(self) -> None:
        log.info(
            "build-medic starting (llm=%s, debounce=%.0fs, concurrency=%d)",
            "on" if self.cfg.llm_enabled else "off",
            self.cfg.debounce_s,
            self.cfg.max_concurrent_episodes,
        )
        while True:
            try:
                await self.sweep_once()
            except Exception:  # noqa: BLE001
                log.exception("sweep failed")
            await asyncio.sleep(self.cfg.poll_interval_s)


async def main() -> None:
    cfg = Config()
    load_kube()
    ops = K8sOps()
    await Reconciler(cfg, ops).run()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
