#!/usr/bin/env bash
# Mode 2 misconfiguration — inject a bad container command so the server
# crashloops. medic/expected-command="" (use image default), so the build-medic
# strips the override and restores the chart default.
#
# Usage: bad-command.sh <namespace> <client-index>
set -euo pipefail
NS="${1:?namespace}"; CLIENT="${2:?client index}"
STS="server-sts-${CLIENT}"
echo "patching $NS/$STS with a crashlooping command override"
kubectl -n "$NS" patch sts "$STS" --type=json \
  -p '[{"op":"add","path":"/spec/template/spec/containers/0/command","value":["sh","-c","echo boom; exit 1"]}]'
kubectl -n "$NS" delete pod "${STS}-0" --ignore-not-found
echo "done — expect CrashLoopBackOff until the build-medic strips the command."
