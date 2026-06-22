#!/usr/bin/env bash
#
# build.sh -- provision everything needed to run the four frontend-bound
# Kubernetes benchmarks and profile them with perf.
#
# Installs (into $BIN): kubectl, kind, kube-burner, clusterloader2.
# Builds (into $BUILD): the scheduler_perf and apiserver integration test
# binaries from a Kubernetes checkout, using the local Go toolchain (the
# crivo go fork) via GOTOOLCHAIN=local.
#
# Override any of the env vars below as needed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

K8S_VERSION="${K8S_VERSION:-v1.31.4}"
KIND_VERSION="${KIND_VERSION:-v0.24.0}"
KUBE_BURNER_VERSION="${KUBE_BURNER_VERSION:-v1.11.1}"
GO="${GO:-go}"                                   # the crivo go fork by default
BIN="${BIN:-$HOME/bin}"
BUILD="${BUILD:-$HOME/.cache/crivo-frontend}"
KUBE_SRC="${KUBE_SRC:-$BUILD/kubernetes}"
PERF_TESTS_SRC="${PERF_TESTS_SRC:-$BUILD/perf-tests}"

mkdir -p "$BIN" "$BUILD"
echo "==> go: $($GO version)"

# ---- CLI tools -------------------------------------------------------------
if [ ! -x "$BIN/kubectl" ]; then
  echo "==> installing kubectl $K8S_VERSION"
  curl -sSLo "$BIN/kubectl" "https://dl.k8s.io/release/${K8S_VERSION}/bin/linux/amd64/kubectl"
  chmod +x "$BIN/kubectl"
fi
if [ ! -x "$BIN/kind" ]; then
  echo "==> installing kind $KIND_VERSION"
  curl -sSLo "$BIN/kind" "https://kind.sigs.k8s.io/dl/${KIND_VERSION}/kind-linux-amd64"
  chmod +x "$BIN/kind"
fi
if [ ! -x "$BIN/kube-burner" ]; then
  echo "==> installing kube-burner $KUBE_BURNER_VERSION"
  V="${KUBE_BURNER_VERSION#v}"
  curl -sSL "https://github.com/kube-burner/kube-burner/releases/download/${KUBE_BURNER_VERSION}/kube-burner-V${V}-linux-x86_64.tar.gz" \
    | tar xz -C "$BIN" kube-burner
  chmod +x "$BIN/kube-burner"
fi

# ---- Kubernetes integration test binaries ----------------------------------
if [ ! -d "$KUBE_SRC" ]; then
  echo "==> cloning kubernetes $K8S_VERSION"
  git clone --depth 1 --branch "$K8S_VERSION" https://github.com/kubernetes/kubernetes.git "$KUBE_SRC"
fi
echo "==> building scheduler_perf + apiserver test binaries (GOTOOLCHAIN=local)"
( cd "$KUBE_SRC"
  GOTOOLCHAIN=local "$GO" test -c -o "$BUILD/sched_perf.test"   ./test/integration/scheduler_perf/
  GOTOOLCHAIN=local "$GO" test -c -o "$BUILD/apiserver_fv.test" ./test/integration/apiserver/ )

# ---- clusterloader2 --------------------------------------------------------
if [ ! -d "$PERF_TESTS_SRC" ]; then
  echo "==> cloning perf-tests (clusterloader2)"
  git clone --depth 1 https://github.com/kubernetes/perf-tests.git "$PERF_TESTS_SRC"
fi
if [ ! -x "$BIN/clusterloader" ]; then
  echo "==> building clusterloader2"
  ( cd "$PERF_TESTS_SRC/clusterloader2" && GOTOOLCHAIN=local "$GO" build -o "$BIN/clusterloader" ./cmd )
fi

cat <<EOF

Build complete.
  BIN   = $BIN            (kubectl, kind, kube-burner, clusterloader)
  BUILD = $BUILD          (sched_perf.test, apiserver_fv.test, kubernetes/, perf-tests/)

NOTE: scheduler_perf and apiserver benchmarks need an 'etcd' binary on PATH
(set ETCD_DIR for run_all.sh). Then run: ./run_all.sh
EOF
