#!/usr/bin/env bash
#
# provision_pipeline.sh -- provision the compiler-sensitive frontend benchmarks
# (scheduler_perf, apiserver, etcd) for the crivo2 pipeline.
#
# Unlike build.sh (which also provisions the live-cluster kube-burner /
# clusterloader2 workloads), this only sets up what the crivo2 compiler-verdict
# pipeline needs: a prebuilt `etcd` binary (kube test dependency), an etcd source
# checkout + benchmark load tool, and a Kubernetes source checkout. The
# scheduler_perf / apiserver integration-test binaries and the etcd server are the
# only frontend workloads built *with the compiler under test*, so they are the
# only ones that isolate a baseline-vs-patched compiler difference. The actual
# per-variant build happens in profile_variant.sh.
#
# Idempotent: safe to call repeatedly. Appends KUBE_SRC / ETCD_DIR assignments to
# $GITHUB_ENV when running under GitHub Actions, and always prints them.
set -euo pipefail

BUILD="${BUILD:-$HOME/.cache/crivo-frontend}"
K8S_VERSION="${K8S_VERSION:-v1.31.4}"
ETCD_VERSION="${ETCD_VERSION:-v3.5.16}"
KUBE_SRC="${KUBE_SRC:-$BUILD/kubernetes}"
ETCD_DIR="${ETCD_DIR:-$BUILD/etcd}"
ETCD_SRC="${ETCD_SRC:-$BUILD/etcd-src}"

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

# ---- etcd SOURCE (built per-variant in profile_variant.sh) -----------------
# Unlike the prebuilt binary above (a kube test dependency), the etcd *server* is
# rebuilt from this source with the compiler under test so it isolates a
# baseline-vs-patched codegen difference. The official `benchmark` load tool is
# built once here (its compiler is irrelevant — only the server PID is profiled).
if [ ! -d "$ETCD_SRC/.git" ]; then
  echo "==> cloning etcd source $ETCD_VERSION"
  git clone --depth 1 --branch "$ETCD_VERSION" \
    https://github.com/etcd-io/etcd.git "$ETCD_SRC" || echo "etcd source clone failed (etcd workload will be skipped)"
fi
if [ -d "$ETCD_SRC" ] && [ ! -x "$ETCD_DIR/benchmark" ]; then
  echo "==> building etcd benchmark load tool"
  ( cd "$ETCD_SRC/tools/benchmark" && go build -o "$ETCD_DIR/benchmark" . ) \
    || echo "etcd benchmark tool build failed (etcd workload will be skipped)"
fi

# ---- Kubernetes source (built per-variant in profile_variant.sh) -----------
if [ ! -d "$KUBE_SRC" ]; then
  echo "==> cloning kubernetes $K8S_VERSION"
  git clone --depth 1 --branch "$K8S_VERSION" \
    https://github.com/kubernetes/kubernetes.git "$KUBE_SRC"
fi

echo "KUBE_SRC=$KUBE_SRC"
echo "ETCD_DIR=$ETCD_DIR"
echo "ETCD_SRC=$ETCD_SRC"
if [ -n "${GITHUB_ENV:-}" ]; then
  {
    echo "KUBE_SRC=$KUBE_SRC"
    echo "ETCD_DIR=$ETCD_DIR"
    echo "ETCD_SRC=$ETCD_SRC"
  } >> "$GITHUB_ENV"
fi
