#!/usr/bin/env bash
# Mode 3 — chaos (recoverable). Cordon every node and force the target client's
# pod to reschedule, so it gets stuck Pending with
# "FailedScheduling: node(s) were unschedulable". This is NOT spec drift, so the
# deterministic playbook can't fix it — the build-medic's LLM tier must diagnose
# it (read the event, list the nodes, find the cordon) and uncordon, a gated
# privileged action.
#
# NOTE: cordon is node-level (cluster-wide), not scoped to one client — this is
# the design's privileged node-remediation case. Always pair with
# uncordon-nodes.sh in teardown so a failed run doesn't leave nodes cordoned.
#
# Usage: cordon-nodes.sh <namespace> <client-index>
set -euo pipefail
NS="${1:?namespace}"; CLIENT="${2:?client index}"
STS="server-sts-${CLIENT}"

echo "cordoning all nodes"
kubectl get nodes -o name | xargs -r kubectl cordon
echo "deleting ${NS}/${STS}-0 so it must reschedule (and can't, while cordoned)"
kubectl -n "$NS" delete pod "${STS}-0" --ignore-not-found
echo "done — expect ${STS}-0 Pending until the build-medic uncordons the nodes."
