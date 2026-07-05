#!/usr/bin/env python3
"""Deploy the Build Medic platform to a Kubernetes cluster.

Does the whole bring-up in order:

  1. namespaces + the runner RBAC (infra/manifests/)
  2. the required secrets — REUSED if they already exist in the cluster, otherwise
     created from environment variables. Anything required that is missing from
     both the cluster and the environment is reported so you can export it and
     re-run; nothing is overwritten.
  3. the platform via Helmfile (ARC runners, Chaos Mesh, and — unless --no-medic
     — the build-medic agent), using the chosen environment overlay.

Secrets (env var it is read from when not already in the cluster):

  arc-runners/github-token        github_token      <- GH_RUNNER_TOKEN (or `gh auth token`)
  build-medic/anthropic-api       ANTHROPIC_API_KEY <- ANTHROPIC_API_KEY
  build-medic/rocketchat-webhook  ROCKETCHAT_URL/…  <- ROCKETCHAT_URL/TOKEN/USER_ID/CHANNEL (opt)

Usage:
  ./deploy.py                       # deploy to context/env 'sc-k8s', agent ON
  ./deploy.py --no-medic            # baseline: platform without the agent
  ./deploy.py --context k3d-build-medic -e k3d
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HELMFILE = ROOT / "infra" / "helmfile.yaml.gotmpl"
MANIFESTS = ROOT / "infra" / "manifests"


@dataclass
class SecretSpec:
    namespace: str
    name: str
    # secret-key -> environment-variable it is populated from
    keys: dict[str, str]
    required: bool
    hint: str
    # if the value can't come from env, an optional callable providing a fallback
    fallback: object = field(default=None)


SECRETS = [
    SecretSpec(
        namespace="arc-runners",
        name="github-token",
        keys={"github_token": "GH_RUNNER_TOKEN"},
        required=True,
        hint="a GitHub PAT with 'repo' scope so ARC can register runners",
    ),
    SecretSpec(
        namespace="build-medic",
        name="anthropic-api",
        keys={"ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY"},
        required=True,
        hint="your Anthropic API key — enables the agent's LLM (tier-2) diagnosis",
    ),
    SecretSpec(
        namespace="build-medic",
        name="rocketchat-webhook",
        keys={
            "ROCKETCHAT_URL": "ROCKETCHAT_URL",
            "ROCKETCHAT_TOKEN": "ROCKETCHAT_TOKEN",
            "ROCKETCHAT_USER_ID": "ROCKETCHAT_USER_ID",
            "ROCKETCHAT_CHANNEL": "ROCKETCHAT_CHANNEL",
        },
        required=False,
        hint="Rocket.Chat REST creds for escalation/success notifications (optional)",
    ),
]

OK, SKIP, NEED = "✓", "–", "✗"  # ✓ – ✗


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("check", True)
    return subprocess.run(cmd, **kw)


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def gh_auth_token() -> str | None:
    """Best-effort token from an authenticated gh CLI (needs repo scope)."""
    if not have("gh"):
        return None
    r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    tok = r.stdout.strip()
    return tok if r.returncode == 0 and tok else None


def secret_exists(ctx: str, ns: str, name: str) -> bool:
    return (
        subprocess.run(
            ["kubectl", "--context", ctx, "get", "secret", name, "-n", ns],
            capture_output=True,
        ).returncode
        == 0
    )


def apply_secret(ctx: str, ns: str, name: str, data: dict[str, str]) -> None:
    """Create/replace an Opaque secret. Values go via stdin, never argv."""
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"name": name, "namespace": ns},
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()},
    }
    run(
        ["kubectl", "--context", ctx, "apply", "-f", "-"],
        input=json.dumps(manifest),
        text=True,
        stdout=subprocess.DEVNULL,
    )


def resolve_from_env(spec: SecretSpec) -> tuple[dict[str, str], list[str]]:
    """Collect the secret's values from the environment. Returns (values, missing_env_vars)."""
    values: dict[str, str] = {}
    missing: list[str] = []
    for key, envvar in spec.keys.items():
        val = os.environ.get(envvar, "").strip()
        if not val and spec.name == "github-token":
            val = (gh_auth_token() or "").strip()
        if val:
            values[key] = val
        else:
            missing.append(envvar)
    return values, missing


def ensure_secrets(ctx: str) -> list[SecretSpec]:
    """Reuse or create each secret. Returns the required ones that are still missing."""
    blocking: list[SecretSpec] = []
    for spec in SECRETS:
        if secret_exists(ctx, spec.namespace, spec.name):
            print(f"  {OK} reusing {spec.namespace}/{spec.name} (already in cluster)")
            continue
        values, missing = resolve_from_env(spec)
        if not values:  # nothing supplied at all
            if spec.required:
                blocking.append(spec)
            else:
                envs = ", ".join(spec.keys.values())
                print(f"  {SKIP} skipping optional {spec.name} (set {envs} to enable)")
            continue
        if missing:  # partially supplied
            if spec.required:
                blocking.append(spec)
            else:
                print(
                    f"  {SKIP} skipping optional {spec.name}: incomplete "
                    f"(missing {', '.join(missing)})"
                )
            continue
        apply_secret(ctx, spec.namespace, spec.name, values)
        print(f"  {OK} created {spec.namespace}/{spec.name} from env")
    return blocking


def main() -> int:
    ap = argparse.ArgumentParser(description="Deploy the Build Medic platform.")
    ap.add_argument("--context", default="sc-k8s", help="kube context (default: sc-k8s)")
    ap.add_argument(
        "-e", "--environment", default="sc-k8s", help="Helmfile environment (default: sc-k8s)"
    )
    ap.add_argument(
        "--no-medic",
        action="store_true",
        help="deploy the platform WITHOUT the agent (the baseline)",
    )
    args = ap.parse_args()
    ctx, env, deploy_medic = args.context, args.environment, not args.no_medic

    # Preflight.
    for tool in ("kubectl", "helmfile"):
        if not have(tool):
            print(f"error: '{tool}' not found on PATH", file=sys.stderr)
            return 1
    if (
        subprocess.run(["kubectl", "config", "get-contexts", ctx], capture_output=True).returncode
        != 0
    ):
        print(f"error: kube context '{ctx}' not found", file=sys.stderr)
        return 1
    if not HELMFILE.exists():
        print(f"error: {HELMFILE} not found (run from the repo root)", file=sys.stderr)
        return 1

    print(
        f"→ deploying to context '{ctx}' "
        f"(environment '{env}', medic={'on' if deploy_medic else 'off'})\n"
    )

    print("→ namespaces + runner RBAC")
    run(["kubectl", "--context", ctx, "apply", "-f", str(MANIFESTS)])

    print("→ secrets")
    blocking = ensure_secrets(ctx)
    if blocking:
        print(f"\n{NEED} missing required secrets — export these and re-run:\n")
        for spec in blocking:
            print(f"  # {spec.hint}")
            for envvar in spec.keys.values():
                print(f"  export {envvar}=...")
            print()
        return 1

    print(f"\n→ helmfile sync (deployMedic={str(deploy_medic).lower()})")
    run(
        [
            "helmfile",
            "--kube-context",
            ctx,
            "-e",
            env,
            "-f",
            str(HELMFILE),
            "--state-values-set",
            f"deployMedic={str(deploy_medic).lower()}",
            "sync",
        ]
    )

    print("\n✓ platform deployed.")
    if deploy_medic:
        print("  the agent is running; prove it with a with/without pair, e.g.:")
        cmd = "gh workflow run integration.yaml -f chaos_mode=misconfig"
        print(f"    {cmd} -f use_medic=false  # fails")
        print(f"    {cmd} -f use_medic=true   # agent fixes it")
    else:
        print("  baseline (no agent) — re-run without --no-medic to deploy it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
