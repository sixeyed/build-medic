# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A demo of an autonomous Kubernetes remediation agent (built on the Claude Agent SDK) for a CI build farm. One long-lived agent watches namespaces labelled `medic/watch=true` and fixes stuck test stacks in two tiers: a deterministic no-LLM playbook that reconciles spec drift back to the `medic/expected-*` annotations, then an LLM diagnosis loop that acts only through two in-process MCP servers (`agent/build_medic/mcp_k8s.py`, `mcp_notify.py`) — never raw kubectl. Design docs in `docs/` (start at `docs/design.md`).

## Commands

Python ≥3.12, managed with `uv` (build backend hatchling, no lockfiles).

- `cd agent && uv run pytest` — unit tests, run standalone. This is the suite to run after agent changes.
- `cd backend && uv run pytest` — integration suite; **fails without a live server + DB** (drives `SERVER_URL` over HTTP, gates on consecutive `/readyz` 200s). In CI it runs in-cluster, sharded with `pytest-split` (group = client index + 1, 1-indexed; pytest exit code 5 "no tests collected" is tolerated).
- Run the agent locally against a cluster (no image rebuild): `cd agent && uv venv && uv pip install -e '.[test]' && MEDIC_DEBOUNCE_S=5 MEDIC_POLL_INTERVAL_S=3 .venv/bin/python -m build_medic.main`
- Deploy: `pwsh infra/bootstrap.ps1 -DeployMedic` (local k3d, full bring-up) or `./deploy.py` (existing cluster; defaults to context/env `sc-k8s`).
- Demo scenarios: `chaos/demo.sh {deploy|misconfig|cordon|chaos|uncordon|status} <ns> <client>`.

Lint and format with ruff from the repo root (config in `ruff.toml`): `uvx ruff check .` and `uvx ruff format .`. Run both after Python changes. House style: type hints everywhere, `from __future__ import annotations`, PEP 604 unions, dataclasses, env-var config with defaults in `config.py`.

## Gotchas

- Secrets are never committed: `deploy.py` reuses secrets already in the cluster, else creates them from env vars (`ANTHROPIC_API_KEY`, `GH_RUNNER_TOKEN`, `ROCKETCHAT_*`). Keep it that way.
- Agent guardrails are enforced in code, not prompts: built-in SDK tools disabled, every write logged via `can_use_tool`, episodes capped by turns and USD budget, `uncordon_node` RBAC-gated behind `allowNodePatch`. Don't relax these when editing the agent.
- The `sc-k8s` overlay pins `dnsConfig ndots:1` on the agent and ARC pods — the home cluster has a DNS search domain that hijacks external hostnames with default `ndots:5`. Don't remove it.
- Overriding the ARC runner container replaces it wholesale: `command: ["/home/runner/run.sh"]` must stay set or runner pods exit `Succeeded` without running jobs.
- Helmfile ordering matters: ARC controller before runner set; ARC CRDs are not upgraded in place (version bump = uninstall/reinstall). Changing `githubConfigUrl` also requires uninstall/reinstall of the runner-set release — an upgrade alone leaves a stale scale-set registration and the listener crashes with `RunnerScaleSetNotFoundException`. Workflows' `runs-on` must equal `runnerScaleSetName` (`build-medic-runners`).
- Chaos Mesh needs the k3s containerd socket `/run/k3s/containerd/containerd.sock` (both k3d and sc-k8s), not the containerd default.
- The `chaos-unrecoverable` pool holds exactly the three sustained `NetworkChaos` faults (partition/loss/delay); PodChaos/StressChaos were evaluated and dropped because the agent can escape them. Docs, `demo.sh`, and `integration.yaml` must stay in sync if it changes.
- Image CI (`.github/workflows/image-ci.yaml`) is `workflow_dispatch` only and pushes `linux/amd64` — sc-k8s is amd64-only.
