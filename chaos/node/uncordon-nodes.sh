#!/usr/bin/env bash
# Cleanup for the cordon scenario — uncordon every node. Idempotent and safe to
# run unconditionally (no-op on already-schedulable nodes). The integration
# workflow runs this in teardown so a run where the agent did NOT uncordon
# (baseline, agent absent) doesn't leave the cluster wedged for the next build.
set -euo pipefail
echo "uncordoning all nodes"
kubectl get nodes -o name | xargs -r kubectl uncordon
