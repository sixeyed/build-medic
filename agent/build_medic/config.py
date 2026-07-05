"""Agent configuration — all from the environment (12-factor)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass
class Config:
    # Namespace selection. A namespace is watched when it carries this label.
    namespace_watch_label: str = os.environ.get("MEDIC_NAMESPACE_LABEL", "medic/watch=true")
    # Also watch the runner namespace explicitly (ARC runners are pods too).
    runner_namespace: str = os.environ.get("MEDIC_RUNNER_NAMESPACE", "arc-runners")

    # How often the reconcile loop sweeps watched namespaces (seconds).
    poll_interval_s: float = _float("MEDIC_POLL_INTERVAL_S", 5.0)

    # A stack must stay unhealthy this long before it counts as "stuck" — stops
    # the agent acting on pods that are merely still starting (debounce).
    debounce_s: float = _float("MEDIC_DEBOUNCE_S", 20.0)

    # After a remediation, how long to watch for recovery before deciding the
    # fault is re-asserting and escalating.
    verify_window_s: float = _float("MEDIC_VERIFY_WINDOW_S", 30.0)

    # Bounded concurrency so cost/blast-radius stays predictable.
    max_concurrent_episodes: int = _int("MEDIC_MAX_CONCURRENCY", 3)

    # LLM tier — per-episode caps (see agent.md). Denominated in USD.
    max_turns: int = _int("MEDIC_MAX_TURNS", 12)
    max_budget_usd: float = _float("MEDIC_MAX_BUDGET_USD", 0.50)
    model: str = os.environ.get("MEDIC_MODEL", "claude-sonnet-4-6")

    # The LLM tier is only engaged when a key is present; otherwise the agent
    # runs the deterministic playbook only and escalates novel cases.
    anthropic_api_key: str = os.environ.get("ANTHROPIC_API_KEY", "")

    # Rocket.Chat escalation. REST (token+uid+channel) is preferred; a webhook is
    # the fallback. The home instance runs on a different cluster, reached over
    # the LAN, so ROCKETCHAT_URL is its LAN address (e.g. http://host:3000), not
    # in-cluster DNS.
    rocketchat_url: str = os.environ.get("ROCKETCHAT_URL", "")
    rocketchat_token: str = os.environ.get("ROCKETCHAT_TOKEN", "")
    rocketchat_user_id: str = os.environ.get("ROCKETCHAT_USER_ID", "")
    rocketchat_channel: str = os.environ.get("ROCKETCHAT_CHANNEL", "")
    rocketchat_webhook_url: str = os.environ.get("ROCKETCHAT_WEBHOOK_URL", "")
    run_id: str = os.environ.get("MEDIC_RUN_ID", "local")
    # owner/repo of the GitHub repo whose Actions run this build belongs to, so
    # an escalation can link straight to the failing run. Empty → no link.
    github_repo: str = os.environ.get("MEDIC_GITHUB_REPO", "")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_api_key)

    def run_id_for(self, namespace: str) -> str:
        """Derive the build run id from the ephemeral namespace (`ci-run-<id>`).

        The agent is farm-wide and has no per-build run id of its own, but the
        provision step names the namespace after the run, so the run id is
        recoverable from it — used to attribute escalations to the right build.
        Falls back to MEDIC_RUN_ID for the runner namespace or anything that
        isn't a build namespace.
        """
        prefix = "ci-run-"
        return namespace[len(prefix) :] if namespace.startswith(prefix) else self.run_id

    def run_url_for(self, namespace: str) -> str:
        """Link to the GitHub Actions run for this build, or "" if unknown.

        Needs MEDIC_GITHUB_REPO set and a build namespace (ci-run-<run_id>) to
        map back to a run — otherwise there is no run to link to.
        """
        if not self.github_repo or not namespace.startswith("ci-run-"):
            return ""
        return f"https://github.com/{self.github_repo}/actions/runs/{self.run_id_for(namespace)}"

    def rocketchat(self):
        from build_medic.notify import RocketChat

        return RocketChat(
            url=self.rocketchat_url,
            token=self.rocketchat_token,
            user_id=self.rocketchat_user_id,
            channel=self.rocketchat_channel,
            webhook_url=self.rocketchat_webhook_url,
        )
