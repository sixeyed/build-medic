#!/usr/bin/env bash
# Mode 2 misconfiguration — drift the live server image to a typo'd tag.
# The medic/expected-image annotation still holds the good value, so the
# build-medic reconciles the live spec back to it (ImagePullBackOff -> fixed).
#
# Usage: bad-image.sh <namespace> <client-index> [bad-tag]
set -euo pipefail
NS="${1:?namespace}"; CLIENT="${2:?client index}"; BAD_TAG="${3:-nope-does-not-exist}"
STS="server-sts-${CLIENT}"

CUR_IMAGE=$(kubectl -n "$NS" get sts "$STS" -o jsonpath='{.spec.template.spec.containers[0].image}')
REPO="${CUR_IMAGE%:*}"
echo "patching $NS/$STS image $CUR_IMAGE -> ${REPO}:${BAD_TAG}"
kubectl -n "$NS" patch sts "$STS" --type=json \
  -p "[{\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/image\",\"value\":\"${REPO}:${BAD_TAG}\"}]"
# Roll the pod so the bad image is pulled immediately.
kubectl -n "$NS" delete pod "${STS}-0" --ignore-not-found
echo "done — expect ImagePullBackOff until the build-medic reconciles."
