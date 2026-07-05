"""Kubernetes operations — the real implementation behind both the deterministic
playbook and the narrow MCP tools the LLM tier calls.

The agent never gets raw kubectl: every write here is a named, auditable
operation. The same functions are wrapped as MCP tools in ``mcp_k8s.py`` so the
LLM tier and the playbook act through exactly one code path.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from kubernetes import client, config
from kubernetes.client.rest import ApiException

log = logging.getLogger("build-medic.k8s")

# The declared-intent annotation contract (handoff.md). These keys ARE the
# contract — written by the server chart, read here. Do not invent variants.
ANN_IMAGE = "medic/expected-image"
ANN_REPLICAS = "medic/expected-replicas"
ANN_COMMAND = "medic/expected-command"

# Container-status reasons that mean "stuck, act now" rather than "still starting".
TERMINAL_WAITING_REASONS = {
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CrashLoopBackOff",
    "CreateContainerConfigError",
}


def load_kube() -> None:
    """Load in-cluster config when running as a pod, else local kubeconfig."""
    try:
        config.load_incluster_config()
        log.info("loaded in-cluster kube config")
    except config.ConfigException:
        config.load_kube_config()
        log.info("loaded local kube config")


@dataclass
class StackHealth:
    namespace: str
    client_index: str
    statefulset: str
    ready: bool
    reason: str  # human-readable summary of why not ready (or "ready")
    expected_replicas: int
    ready_replicas: int
    pod_reason: str = ""  # terminal container-waiting reason, if any


@dataclass
class ReconcileResult:
    drift_found: bool
    actions: list[str] = field(default_factory=list)
    # Patching a StatefulSet template does NOT recreate a pod already wedged in
    # ImagePullBackOff/CrashLoop; an image/command fix must be followed by a pod
    # restart so the running pod adopts the corrected spec. Replica changes do
    # not need this (scaling up creates a fresh pod).
    needs_pod_roll: bool = False

    @property
    def reconciled(self) -> bool:
        return self.drift_found and bool(self.actions)


class K8sOps:
    def __init__(self) -> None:
        self.core = client.CoreV1Api()
        self.apps = client.AppsV1Api()

    # ---- read operations (diagnosis) -----------------------------------

    def list_watched_namespaces(self, label_selector: str, runner_ns: str) -> list[str]:
        names: set[str] = set()
        try:
            resp = self.core.list_namespace(label_selector=label_selector)
            names.update(ns.metadata.name for ns in resp.items)
        except ApiException as exc:  # noqa: PERF203
            log.warning("listing watched namespaces failed: %s", exc)
        # The runner namespace is watched even without the label.
        if runner_ns:
            try:
                self.core.read_namespace(runner_ns)
                names.add(runner_ns)
            except ApiException:
                pass
        return sorted(names)

    def list_server_statefulsets(self, namespace: str) -> list[Any]:
        try:
            return self.apps.list_namespaced_stateful_set(
                namespace, label_selector="role=server"
            ).items
        except ApiException as exc:
            log.warning("listing statefulsets in %s failed: %s", namespace, exc)
            return []

    def stack_health(self, sts: Any) -> StackHealth:
        ns = sts.metadata.namespace
        name = sts.metadata.name
        labels = sts.metadata.labels or {}
        ann = sts.metadata.annotations or {}
        expected = int(ann.get(ANN_REPLICAS, sts.spec.replicas or 1))
        ready = sts.status.ready_replicas or 0

        # Replica drift (e.g. scaled to 0) — no pod will exist to inspect.
        if ready < expected:
            pod_reason = self._first_terminal_pod_reason(ns, labels.get("client", ""))
            reason = f"{ready}/{expected} replicas ready" + (
                f"; pod {pod_reason}" if pod_reason else ""
            )
            return StackHealth(
                namespace=ns,
                client_index=labels.get("client", ""),
                statefulset=name,
                ready=False,
                reason=reason,
                expected_replicas=expected,
                ready_replicas=ready,
                pod_reason=pod_reason,
            )

        return StackHealth(
            namespace=ns,
            client_index=labels.get("client", ""),
            statefulset=name,
            ready=True,
            reason="ready",
            expected_replicas=expected,
            ready_replicas=ready,
        )

    def _first_terminal_pod_reason(self, namespace: str, client_index: str) -> str:
        for pod in self._pods_for_client(namespace, client_index, role="server"):
            for cs in pod.status.container_statuses or []:
                waiting = cs.state.waiting if cs.state else None
                if waiting and waiting.reason in TERMINAL_WAITING_REASONS:
                    return waiting.reason
                last = cs.last_state.terminated if cs.last_state else None
                if last and last.reason == "OOMKilled":
                    return "OOMKilled"
        return ""

    def _pods_for_client(self, namespace: str, client_index: str, role: str) -> list[Any]:
        sel = f"client={client_index},role={role}" if client_index else f"role={role}"
        try:
            return self.core.list_namespaced_pod(namespace, label_selector=sel).items
        except ApiException:
            return []

    def get_pod_status(self, namespace: str, name: str) -> dict[str, Any]:
        pod = self.core.read_namespaced_pod(name, namespace)
        return {
            "name": name,
            "phase": pod.status.phase,
            "conditions": {c.type: c.status for c in (pod.status.conditions or [])},
            "containers": [
                {
                    "name": cs.name,
                    "ready": cs.ready,
                    "restartCount": cs.restart_count,
                    "waiting": cs.state.waiting.reason if cs.state and cs.state.waiting else None,
                    "lastTerminated": (
                        cs.last_state.terminated.reason
                        if cs.last_state and cs.last_state.terminated
                        else None
                    ),
                }
                for cs in (pod.status.container_statuses or [])
            ],
        }

    def get_pod_events(self, namespace: str, name: str) -> list[str]:
        field_selector = f"involvedObject.name={name}"
        try:
            evs = self.core.list_namespaced_event(namespace, field_selector=field_selector).items
        except ApiException:
            return []
        return [f"{e.reason}: {e.message}" for e in evs[-15:]]

    def list_nodes(self) -> list[dict[str, Any]]:
        """Node names with schedulability — lets the agent discover a cordon.

        A pod stuck Pending only reports `FailedScheduling: node(s) were
        unschedulable`; it does not name the nodes. The agent reads this to find
        which nodes are cordoned before calling uncordon_node.
        """
        try:
            nodes = self.core.list_node().items
        except ApiException as exc:
            log.warning("listing nodes failed: %s", exc)
            return []
        out = []
        for n in nodes:
            ready = next(
                (c.status for c in (n.status.conditions or []) if c.type == "Ready"),
                "Unknown",
            )
            out.append(
                {
                    "name": n.metadata.name,
                    "cordoned": bool(n.spec.unschedulable),
                    "ready": ready,
                }
            )
        return out

    def get_pod_logs(self, namespace: str, name: str, tail: int = 50) -> str:
        try:
            return self.core.read_namespaced_pod_log(name, namespace, tail_lines=tail)
        except ApiException as exc:
            return f"<could not read logs: {exc.reason}>"

    # ---- write operations (remediation) --------------------------------

    def reconcile_to_intent(self, namespace: str, statefulset: str) -> ReconcileResult:
        """Restore a drifted live StatefulSet spec to its declared intent.

        Compares the live spec against the medic/* annotations and applies a
        single JSON Patch for any delta: image, replicas, or a stray container
        command. JSON Patch is used (not an object merge patch) because removing
        a field — stripping a command override — requires an explicit ``remove``
        op; a merge patch silently drops null fields and leaves the field set.
        """
        sts = self.apps.read_namespaced_stateful_set(statefulset, namespace)
        ann = sts.metadata.annotations or {}
        container = sts.spec.template.spec.containers[0]
        result = ReconcileResult(drift_found=False)
        ops: list[dict[str, Any]] = []

        expected_image = ann.get(ANN_IMAGE)
        if expected_image and container.image != expected_image:
            result.drift_found = True
            result.needs_pod_roll = True
            result.actions.append(f"image {container.image!r} -> {expected_image!r}")
            ops.append(
                {
                    "op": "replace",
                    "path": "/spec/template/spec/containers/0/image",
                    "value": expected_image,
                }
            )

        if ANN_REPLICAS in ann:
            expected_replicas = int(ann[ANN_REPLICAS])
            if (sts.spec.replicas or 0) != expected_replicas:
                result.drift_found = True
                result.actions.append(f"replicas {sts.spec.replicas} -> {expected_replicas}")
                ops.append(
                    {
                        "op": "replace",
                        "path": "/spec/replicas",
                        "value": expected_replicas,
                    }
                )

        # Empty expected-command means "use the image default"; a set command is drift.
        expected_command = ann.get(ANN_COMMAND, "")
        if expected_command == "" and container.command:
            result.drift_found = True
            result.needs_pod_roll = True
            result.actions.append(f"strip command {container.command!r}")
            ops.append(
                {
                    "op": "remove",
                    "path": "/spec/template/spec/containers/0/command",
                }
            )
            if container.args:
                ops.append(
                    {
                        "op": "remove",
                        "path": "/spec/template/spec/containers/0/args",
                    }
                )

        if ops:
            self.apps.patch_namespaced_stateful_set(statefulset, namespace, ops)
            log.info(
                "reconciled %s/%s: %s",
                namespace,
                statefulset,
                "; ".join(result.actions),
            )
        return result

    def restart_pod(self, namespace: str, name: str) -> str:
        """Delete a pod; its StatefulSet recreates the same ordinal/DNS/PVC."""
        self.core.delete_namespaced_pod(name, namespace)
        log.info("restarted (deleted) pod %s/%s", namespace, name)
        return f"deleted pod {name}"

    def restart_stack_pods(self, namespace: str, client_index: str) -> list[str]:
        """Restart every server pod of a stack so it adopts a corrected spec."""
        restarted = []
        for pod in self._pods_for_client(namespace, client_index, role="server"):
            restarted.append(self.restart_pod(namespace, pod.metadata.name))
        return restarted

    def rollback_release(self, namespace: str, statefulset: str) -> str:
        """Revert image drift to declared intent.

        For this prototype rollback collapses onto reconcile_to_intent's image
        path (see agent.md open question — the annotation already carries the
        last-good image). Kept as a named tool for the LLM tier's vocabulary.
        """
        result = self.reconcile_to_intent(namespace, statefulset)
        return "; ".join(result.actions) or "no drift to roll back"

    def uncordon_node(self, name: str) -> str:
        """Clear a node cordon (privileged — gated by RBAC and hooks)."""
        self.core.patch_node(name, {"spec": {"unschedulable": False}})
        log.info("uncordoned node %s", name)
        return f"uncordoned {name}"
