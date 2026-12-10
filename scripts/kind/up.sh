#!/usr/bin/env bash
# Creates the local test cluster and deploys the controller and fastcollector.
#   scripts/kind/up.sh [cluster-name]      (default k8s-ctrl; context kind-<name>)
# Delete with: kind delete cluster --name <cluster-name>
set -euo pipefail
NAME=${1:-k8s-ctrl}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)

if ! kind get clusters | grep -qx "$NAME"; then
    kind create cluster --name "$NAME" --config "$ROOT/scripts/kind/kind.yaml"
fi
kubectl --context "kind-$NAME" apply -f "$ROOT/collector.yaml" -f "$ROOT/fuzzy-ctrl.yaml"
kubectl --context "kind-$NAME" rollout status daemonset/fastcollector --timeout=300s
kubectl --context "kind-$NAME" rollout status deployment/fuzzy-ctrl-cpp --timeout=300s
echo "ready: context kind-$NAME, controller at http://127.0.0.1:30005/control"
