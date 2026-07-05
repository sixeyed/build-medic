#!/usr/bin/env bash
# Mode 2 misconfiguration — scale a server stack to 0 replicas. No server pod
# exists, so the client cannot connect. medic/expected-replicas="1" lets the
# build-medic scale it back.
#
# Usage: replicas-zero.sh <namespace> <client-index>
set -euo pipefail
NS="${1:?namespace}"; CLIENT="${2:?client index}"
STS="server-sts-${CLIENT}"
echo "scaling $NS/$STS to 0 replicas"
kubectl -n "$NS" scale sts "$STS" --replicas=0
echo "done — expect no server pod until the build-medic scales back to 1."
