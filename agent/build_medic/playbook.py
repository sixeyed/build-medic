"""Deterministic remediation playbook — tier 1 of the decision model.

Handles the unambiguous catalogued cases cheaply, with no LLM call. Its most
important job is reconciling a drifted live spec back to the stack's declared
intent (bad image tag, replicas 0, stray command). Returns an outcome the main
loop uses to decide whether to verify-and-stop, hand to the LLM tier, or
escalate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from build_medic.k8s_ops import K8sOps, StackHealth

log = logging.getLogger("build-medic.playbook")


@dataclass
class Outcome:
    handled: bool  # the playbook took a corrective action
    actions: list[str]  # what it did (for audit / escalation)
    needs_llm: bool  # unrecognised — hand to the LLM tier if available
    summary: str


def diagnose_and_reconcile(ops: K8sOps, health: StackHealth) -> Outcome:
    """Tier-1 diagnosis for one stuck stack.

    Every Mode-2 misconfiguration (typo'd image, replicas 0, bad command)
    surfaces as drift between the live StatefulSet spec and its medic/*
    annotations, so a single reconcile fixes all three. Anything that is NOT
    spec drift (a running fault, an unknown reason) is flagged for the LLM tier.
    """
    result = ops.reconcile_to_intent(health.namespace, health.statefulset)
    if result.reconciled:
        actions = list(result.actions)
        # An image/command fix only changes the StatefulSet template; the wedged
        # pod must be restarted to adopt it (a replica change needs no roll).
        if result.needs_pod_roll:
            rolled = ops.restart_stack_pods(health.namespace, health.client_index)
            actions.extend(rolled)
        return Outcome(
            handled=True,
            actions=actions,
            needs_llm=False,
            summary=f"reconciled drift to intent: {'; '.join(actions)}",
        )

    # No declared-intent drift. The stack is unhealthy for some other reason
    # (a live chaos fault, a slow dependency, something novel) — that is the
    # LLM tier's job, or an escalation if the LLM tier is unavailable.
    return Outcome(
        handled=False,
        actions=[],
        needs_llm=True,
        summary=f"no spec drift found; reason: {health.reason}",
    )
