#!/usr/bin/env bash
#
# provision_pipeline.sh -- provision the compiler-sensitive frontend benchmarks
# (scheduler_perf, apiserver) for the crivo2 pipeline.
#
# Unlike build.sh (which also provisions the live-cluster kube-burner /
# clusterloader2 workloads), this only sets up what the crivo2 compiler-verdict
# pipeline needs: an `etcd` binary and a Kubernetes source checkout. The
# scheduler_perf and apiserver integration-test binaries are the only frontend
# workloads built *with the compiler under test*, so they are the only ones that
# isolate a baseline-vs-patched compiler difference. The actual per-variant build
# happens in profile_variant.sh.
#
# Idempotent: safe to call repeatedly. Appends KUBE_SRC / ETCD_DIR assignments to
# $GITHUB_ENV when running under GitHub Actions, and always prints them.
set -euo pipefail

BUILD="${BUILD:-$HOME/.cache/crivo-frontend}"
K8S_VERSION="${K8S_VERSION:-v1.31.4}"
ETCD_VERSION="${ETCD_VERSION:-v3.5.16}"
KUBE_SRC="${KUBE_SRC:-$BUILD/kubernetes}"
ETCD_DIR="${ETCD_DIR:-$BUILD/etcd}"

mkdir -p "$BUILD" "$ETCD_DIR"

# ---- etcd (required by the kube integration-test framework) ----------------
if ! command -v etcd >/dev/null 2>&1 && [ ! -x "$ETCD_DIR/etcd" ]; then
  echo "==> installing etcd $ETCD_VERSION"
  curl -sSL "https://github.com/etcd-io/etcd/releases/download/${ETCD_VERSION}/etcd-${ETCD_VERSION}-linux-amd64.tar.gz" \
    | tar xz -C "$ETCD_DIR" --strip-components=1 \
        "etcd-${ETCD_VERSION}-linux-amd64/etcd" \
        "etcd-${ETCD_VERSION}-linux-amd64/etcdctl"
fi
if command -v etcd >/dev/null 2>&1; then
  ETCD_DIR="$(dirname "$(command -v etcd)")"
fi
echo "==> etcd: $("$ETCD_DIR/etcd" --version 2>/dev/null | head -1 || echo "$ETCD_DIR/etcd")"

# ---- Kubernetes source (built per-variant in profile_variant.sh) -----------
if [ ! -d "$KUBE_SRC" ]; then
  echo "==> cloning kubernetes $K8S_VERSION"
  git clone --depth 1 --branch "$K8S_VERSION" \
    https://github.com/kubernetes/kubernetes.git "$KUBE_SRC"
fi

echo "KUBE_SRC=$KUBE_SRC"
echo "ETCD_DIR=$ETCD_DIR"
if [ -n "${GITHUB_ENV:-}" ]; then
  {
    echo "KUBE_SRC=$KUBE_SRC"
    echo "ETCD_DIR=$ETCD_DIR"
  } >> "$GITHUB_ENV"
fi
