#!/usr/bin/env bash
# Local demo driver: deploy a stack, then inject a fault and watch the
# build-medic handle it. Assumes the k3d cluster is up (infra/bootstrap.ps1) and
# the build-medic agent is running (in-cluster or locally). See README.md.
#
# Usage:
#   chaos/demo.sh deploy   <namespace> <client>
#   chaos/demo.sh misconfig <namespace> <client> [bad-image|replicas-zero|bad-command]
#   chaos/demo.sh cordon   <namespace> <client>   # chaos-recoverable: agent uncordons
#   chaos/demo.sh chaos    <namespace> <client> [experiment]  # mode 4: random unless named
#   chaos/demo.sh uncordon                         # cleanup
#   chaos/demo.sh status   <namespace> <client>
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
CMD="${1:?deploy|misconfig|cordon|chaos|uncordon|status}"

case "$CMD" in
  deploy)
    NS="${2:?namespace}"; CLIENT="${3:?client index}"
    kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f -
    kubectl label namespace "$NS" medic/watch=true --overwrite
    helm upgrade --install "stack-${CLIENT}" "$ROOT/charts/server" \
      -n "$NS" --set client="$CLIENT" --set image.tag=local --wait
    ;;
  misconfig)
    NS="${2:?namespace}"; CLIENT="${3:?client index}"; FAULT="${4:-bad-image}"
    bash "$HERE/misconfig/${FAULT}.sh" "$NS" "$CLIENT"
    ;;
  cordon)
    NS="${2:?namespace}"; CLIENT="${3:?client index}"
    bash "$HERE/node/cordon-nodes.sh" "$NS" "$CLIENT"
    ;;
  chaos)
    NS="${2:?namespace}"; CLIENT="${3:?client index}"
    pool=(network-partition network-loss network-delay)
    PICK="${4:-${pool[RANDOM % ${#pool[@]}]}}"
    echo "mode 4 — running experiment '$PICK' (agent must diagnose it)"
    sed -e "s/__NS__/$NS/g" -e "s/__CLIENT__/$CLIENT/g" \
      "$HERE/experiments/${PICK}.yaml" | kubectl apply -f -
    ;;
  uncordon)
    bash "$HERE/node/uncordon-nodes.sh"
    ;;
  status)
    NS="${2:?namespace}"; CLIENT="${3:?client index}"
    kubectl -n "$NS" get sts "server-sts-${CLIENT}" \
      -o jsonpath='image={.spec.template.spec.containers[0].image} replicas={.spec.replicas} command={.spec.template.spec.containers[0].command}{"\n"}'
    kubectl -n "$NS" get pods -l "client=${CLIENT}"
    ;;
  *) echo "unknown command: $CMD" >&2; exit 1 ;;
esac
