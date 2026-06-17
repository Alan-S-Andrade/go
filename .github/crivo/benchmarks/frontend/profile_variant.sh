#!/usr/bin/env bash
#
# profile_variant.sh -- build + perf-profile the compiler-sensitive frontend
# benchmarks (scheduler_perf, apiserver) with ONE Go toolchain variant, writing a
# `perf stat` text report per benchmark in the report layout consumed by
# frontend_tiered_score.py:
#
#     $REPORT_ROOT/<bench>/<VARIANT>/perf_stat.txt
#
# The test binaries are (re)built with the variant's compiler via
# GOTOOLCHAIN=local, so each variant's binary genuinely reflects that compiler's
# code generation. Each benchmark is then run under `perf stat` with the SAME
# events / TMA metrics as the HotelReservation stage, so the identical
# frontend_tiered_score.py scoring applies apples-to-apples across all workloads.
#
# Required env:
#   VARIANT      baseline | patched      (output subdir name)
#   GO           path to the go binary built by this variant's compiler
#   GOROOT       GOROOT for that go
# From provision_pipeline.sh (or auto-detected):
#   KUBE_SRC     kubernetes source checkout
#   ETCD_DIR     dir containing the etcd binary
# Optional:
#   REPORT_ROOT          default /tmp/crivo2/frontend
#   PERF_EVENTS          comma-separated perf events (defaults match HotelReservation)
#   PERF_TMA             comma-separated perf -M metrics (defaults match HotelReservation)
#   SCHED_NODES          scheduler_perf node count label (default 5000Nodes)
#   APISERVER_BENCHTIME  apiserver -test.benchtime (default 10s)
#
# Requires passwordless `sudo perf`. Never fails the caller fatally: a benchmark
# that cannot build or run is skipped (no perf_stat.txt written) so the pipeline
# aggregate degrades gracefully to whatever workloads succeeded.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

VARIANT="${VARIANT:?profile_variant.sh needs VARIANT (baseline|patched)}"
GO="${GO:?profile_variant.sh needs GO (path to go binary)}"
GOROOT="${GOROOT:?profile_variant.sh needs GOROOT}"
BUILD="${BUILD:-$HOME/.cache/crivo-frontend}"
KUBE_SRC="${KUBE_SRC:-$BUILD/kubernetes}"
ETCD_DIR="${ETCD_DIR:-$BUILD/etcd}"
REPORT_ROOT="${REPORT_ROOT:-/tmp/crivo2/frontend}"
SCHED_NODES="${SCHED_NODES:-5000Nodes}"
APISERVER_BENCHTIME="${APISERVER_BENCHTIME:-10s}"
PERF_EVENTS="${PERF_EVENTS:-cycles,instructions,L1-icache-load-misses,iTLB-load-misses,L1-dcache-loads,L1-dcache-load-misses,LLC-load-misses,branch-load-misses,branch-misses,r2424,baclears.any}"
PERF_TMA="${PERF_TMA:-tma_backend_bound,tma_bad_speculation,tma_frontend_bound,tma_retiring}"

export GOTOOLCHAIN=local
export GOROOT
export PATH="$GOROOT/bin:$ETCD_DIR:$PATH"

echo "===================================================================="
echo "profile_variant: VARIANT=$VARIANT  go=$("$GO" version 2>/dev/null || echo "$GO")"
echo "  KUBE_SRC=$KUBE_SRC  ETCD_DIR=$ETCD_DIR  REPORT_ROOT=$REPORT_ROOT"
echo "===================================================================="

if ! command -v perf >/dev/null 2>&1; then
  echo "⚠ perf not available — cannot profile frontend benchmarks; skipping."
  exit 0
fi

# perf_capture <outfile> <command...>  -- run a command under perf stat (text
# format) with the canonical events, profiling just that process subtree.
perf_capture() {
  local out="$1"; shift
  mkdir -p "$(dirname "$out")"
  sudo perf stat -e "$PERF_EVENTS" -M "$PERF_TMA" -o "$out" -- "$@" >/dev/null 2>&1
}

build_test_bin() {
  # build_test_bin <pkg> <out-binary>
  local pkg="$1" outbin="$2"
  ( cd "$KUBE_SRC" && "$GO" test -c -o "$outbin" "$pkg" ) >/dev/null 2>"$outbin.build.log"
}

# ---- 1) scheduler_perf -----------------------------------------------------
sched_perf() {
  local d="$REPORT_ROOT/scheduler_perf/$VARIANT"; mkdir -p "$d"
  local bin="$BUILD/sched_perf.$VARIANT.test"
  echo "==> [$VARIANT] building scheduler_perf.test"
  if ! build_test_bin ./test/integration/scheduler_perf/ "$bin"; then
    echo "  ⚠ scheduler_perf build failed:"; tail -8 "$bin.build.log" 2>/dev/null
    return 0
  fi
  echo "==> [$VARIANT] profiling scheduler_perf (SchedulingBasic/$SCHED_NODES)"
  perf_capture "$d/perf_stat.txt" bash -c \
    "cd '$KUBE_SRC/test/integration/scheduler_perf' && \
     '$bin' -test.run='^\$' \
       -test.bench='BenchmarkPerfScheduling/SchedulingBasic/$SCHED_NODES' \
       -test.benchtime=1x -perf-scheduling-label-filter=performance" \
    || echo "  ⚠ scheduler_perf run failed"
  echo "  --- scheduler_perf/$VARIANT perf_stat ---"; sed -n '1,40p' "$d/perf_stat.txt" 2>/dev/null
}

# ---- 2) apiserver ----------------------------------------------------------
apiserver() {
  local d="$REPORT_ROOT/apiserver/$VARIANT"; mkdir -p "$d"
  local bin="$BUILD/apiserver_fv.$VARIANT.test"
  echo "==> [$VARIANT] building apiserver_fv.test"
  if ! build_test_bin ./test/integration/apiserver/ "$bin"; then
    echo "  ⚠ apiserver build failed:"; tail -8 "$bin.build.log" 2>/dev/null
    return 0
  fi
  echo "==> [$VARIANT] profiling apiserver (FieldValidation/Post/post-strict-validation)"
  perf_capture "$d/perf_stat.txt" bash -c \
    "'$bin' -test.run='^\$' \
       -test.bench='BenchmarkFieldValidation/Post/post-strict-validation\$' \
       -test.benchtime='$APISERVER_BENCHTIME'" \
    || echo "  ⚠ apiserver run failed"
  echo "  --- apiserver/$VARIANT perf_stat ---"; sed -n '1,40p' "$d/perf_stat.txt" 2>/dev/null
}

sched_perf
apiserver
echo "✅ profile_variant ($VARIANT) complete."
