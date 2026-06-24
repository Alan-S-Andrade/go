#!/usr/bin/env bash
#
# profile_variant.sh -- build + perf-profile the compiler-sensitive frontend
# benchmarks (scheduler_perf, apiserver, etcd) with ONE Go toolchain variant,
# writing a `perf stat` text report per benchmark in the report layout consumed by
# frontend_tiered_score.py:
#
#     $REPORT_ROOT/<bench>/<VARIANT>/perf_stat.txt      (trial 1)
#     $REPORT_ROOT/<bench>/<VARIANT>/perf_stat.r2.txt   (trial 2)
#     ...                                               (trial REPS)
#
# Each benchmark is measured REPS times (default 3). frontend_tiered_score.py
# globs every `*perf_stat*.txt` in a variant dir as a separate trial and
# aggregates them (mean per metric + a relative-stdev noise band), so a single
# noisy micro-run can no longer decide a verdict: a swing within the trial-to-trial
# variance is reported as "noise", not a regression.
#
# The test binaries (and the etcd server) are (re)built with the variant's
# compiler via GOTOOLCHAIN=local, so each variant's binary genuinely reflects that
# compiler's code generation. scheduler_perf/apiserver run under `perf stat` in
# command mode; etcd runs its server under a heavy `benchmark` load while perf
# attaches to the server PID. All use the SAME events / TMA metrics as the
# HotelReservation stage, so the identical frontend_tiered_score.py scoring applies
# apples-to-apples across all workloads.
#
# Required env:
#   VARIANT      baseline | patched      (output subdir name)
#   GO           path to the go binary built by this variant's compiler
#   GOROOT       GOROOT for that go
# From provision_pipeline.sh (or auto-detected):
#   KUBE_SRC     kubernetes source checkout
#   ETCD_DIR     dir containing the prebuilt etcd + etcdctl + benchmark binaries
#   ETCD_SRC     etcd source checkout (the server is rebuilt from here per-variant)
# Optional:
#   REPORT_ROOT          default /tmp/opt/frontend
#   PERF_EVENTS          comma-separated perf events (defaults match HotelReservation)
#   PERF_TMA             comma-separated perf -M metrics (defaults match HotelReservation)
#   SCHED_NODES          scheduler_perf node count label (default 5000Nodes)
#   APISERVER_BENCHTIME  apiserver -test.benchtime (default 10s)
#   APISERVER_MIN_WINDOW minimum valid perf wall window for an apiserver trial,
#                        seconds (default = APISERVER_BENCHTIME/2, min 3); a run
#                        shorter than this is treated as a failed (port-race) run
#   APISERVER_SETTLE     seconds to wait before each apiserver trial so the prior
#                        trial's embedded etcd/apiserver frees its ports (default 5)
#   APISERVER_MAX_TRIES  max attempts to obtain one valid apiserver trial (default 4)
#   REPS                 number of measured repetitions per benchmark (default 3)
#   ETCD_CONNS           etcd benchmark gRPC connections (default 100)
#   ETCD_CLIENTS         etcd benchmark concurrent clients (default 1000)
#   ETCD_TOTAL           etcd benchmark put operations (default 1000000)
#   ETCD_VALSIZE         etcd benchmark value size in bytes (default 256)
#   ETCD_WINDOW          perf attach window over the etcd server, seconds (default 20)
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
ETCD_SRC="${ETCD_SRC:-$BUILD/etcd-src}"
REPORT_ROOT="${REPORT_ROOT:-/tmp/opt/frontend}"
SCHED_NODES="${SCHED_NODES:-5000Nodes}"
APISERVER_BENCHTIME="${APISERVER_BENCHTIME:-10s}"
REPS="${REPS:-3}"
case "$REPS" in ''|*[!0-9]*) REPS=3 ;; esac
[ "$REPS" -ge 1 ] 2>/dev/null || REPS=3
ETCD_CONNS="${ETCD_CONNS:-100}"
ETCD_CLIENTS="${ETCD_CLIENTS:-1000}"
ETCD_TOTAL="${ETCD_TOTAL:-1000000}"
ETCD_VALSIZE="${ETCD_VALSIZE:-256}"
ETCD_WINDOW="${ETCD_WINDOW:-20}"
PERF_EVENTS="${PERF_EVENTS:-cycles,instructions,L1-icache-load-misses,iTLB-load-misses,L1-dcache-loads,L1-dcache-load-misses,LLC-load-misses,branch-load-misses,branch-misses,r2424,baclears.any}"
PERF_TMA="${PERF_TMA:-tma_backend_bound,tma_bad_speculation,tma_frontend_bound,tma_retiring}"

export GOTOOLCHAIN=local
export GOROOT
export PATH="$GOROOT/bin:$ETCD_DIR:$PATH"

# ---- locate a real etcd binary -------------------------------------------------
# The scheduler_perf and apiserver integration benchmarks start an EMBEDDED etcd
# via k8s.io/kubernetes/test/integration/framework, which execs `etcd` via a PATH
# lookup. Two things otherwise break that lookup:
#   1) the default ETCD_DIR ($BUILD/etcd) can be empty (etcd lives elsewhere), and
#   2) we profile under `sudo perf`, and sudo's secure_path RESETS PATH — so any
#      directory we export here is stripped inside the profiled process.
# So we resolve a real etcd binary now and force its directory onto PATH *inside*
# every sudo-wrapped command (see perf_capture*). Without this the benchmark dies
# in ~0.07s with "could not find etcd in PATH" and records garbage counters.
ETCD_BIN="${ETCD_BIN:-}"
[ -n "$ETCD_BIN" ] && [ ! -x "$ETCD_BIN" ] && ETCD_BIN=""
[ -z "$ETCD_BIN" ] && ETCD_BIN="$(command -v etcd 2>/dev/null || true)"
for _cand in "$ETCD_DIR/etcd" "$HOME/etcd/bin/etcd" "$ETCD_DIR/bin/etcd"; do
  [ -z "$ETCD_BIN" ] && [ -x "$_cand" ] && ETCD_BIN="$_cand"
done
ETCD_PATH_DIR="${ETCD_BIN:+$(dirname "$ETCD_BIN")}"
# PATH forced into every profiled (sudo'd) process: real etcd dir first, then the
# variant's go, the configured ETCD_DIR, and the standard sudo secure_path dirs.
RUN_PATH="${ETCD_PATH_DIR:+$ETCD_PATH_DIR:}$GOROOT/bin:$ETCD_DIR:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# resolve_tool <name> -- echo the first executable <name> found across the etcd
# tool directories (ETCD_DIR, the resolved etcd's dir, $HOME/etcd/bin) or PATH.
# These tools (benchmark, etcdctl) are provisioned next to the etcd binary, which
# is not always ETCD_DIR — so look in every plausible location.
resolve_tool() {
  local name="$1" c
  for c in "$ETCD_DIR/$name" "${ETCD_PATH_DIR:+$ETCD_PATH_DIR/$name}" "$HOME/etcd/bin/$name"; do
    [ -n "$c" ] && [ -x "$c" ] && { echo "$c"; return 0; }
  done
  command -v "$name" 2>/dev/null || true
}

echo "===================================================================="
echo "profile_variant: VARIANT=$VARIANT  go=$("$GO" version 2>/dev/null || echo "$GO")"
echo "  KUBE_SRC=$KUBE_SRC  ETCD_DIR=$ETCD_DIR  REPORT_ROOT=$REPORT_ROOT"
echo "  etcd=${ETCD_BIN:-<NOT FOUND — integration benchmarks will fail>}"
echo "===================================================================="

if [ -z "$ETCD_BIN" ]; then
  echo "::warning::no etcd binary found (looked in ETCD_DIR, \$HOME/etcd/bin, PATH);" \
       "scheduler_perf/apiserver will fail to start their embedded etcd."
fi

if ! command -v perf >/dev/null 2>&1; then
  echo "perf not available — cannot profile frontend benchmarks; skipping."
  exit 0
fi

# rep_outfile <dir> <idx>  -- per-trial perf_stat path. Trial 1 keeps the
# canonical name `perf_stat.txt`; later trials are `perf_stat.r<idx>.txt`. All
# match frontend_tiered_score.py's `*perf_stat*.txt` glob, so each is scored as a
# separate trial of the same variant.
rep_outfile() {
  local d="$1" i="$2"
  if [ "$i" -le 1 ]; then echo "$d/perf_stat.txt"; else echo "$d/perf_stat.r$i.txt"; fi
}

# perf_capture <outfile> <command...>  -- run a command under perf stat (text
# format) with the canonical events, profiling just that process subtree. We force
# RUN_PATH via `env` because sudo's secure_path resets PATH (so the integration
# framework can still find `etcd`).
perf_capture() {
  local out="$1"; shift
  mkdir -p "$(dirname "$out")"
  sudo perf stat -e "$PERF_EVENTS" -M "$PERF_TMA" -o "$out" -- env "PATH=$RUN_PATH" "$@" >/dev/null 2>&1
}

# perf_capture_pid <outfile> <pid> <window-seconds>  -- attach perf to a live
# server process for a fixed window (text format, same events as perf_capture).
perf_capture_pid() {
  local out="$1" pid="$2" window="$3"
  mkdir -p "$(dirname "$out")"
  sudo perf stat -e "$PERF_EVENTS" -M "$PERF_TMA" -o "$out" -p "$pid" -- sleep "$window" >/dev/null 2>&1
}

# perf_capture_log <outfile> <logfile> <command...>  -- like perf_capture but
# tees the profiled command's own stdout/stderr to <logfile> instead of dropping
# it, so a fast-exiting / failed micro-benchmark can be diagnosed.
perf_capture_log() {
  local out="$1" log="$2"; shift 2
  mkdir -p "$(dirname "$out")"
  sudo perf stat -e "$PERF_EVENTS" -M "$PERF_TMA" -o "$out" -- env "PATH=$RUN_PATH" "$@" >"$log" 2>&1
}

# perf_window_seconds <outfile>  -- echo the "seconds time elapsed" wall window
# perf recorded for a run (0 if missing/unparseable). A valid measurement must
# cover a real window; a sub-second value means the workload never actually ran.
perf_window_seconds() {
  local v
  v="$(awk '/seconds time elapsed/ {gsub(/,/,"",$1); print $1+0; exit}' "$1" 2>/dev/null)"
  echo "${v:-0}"
}

# capture_valid <outfile> <label> <min_window> <settle> <max_tries> -- <command...>
# Run <command...> under perf, but only ACCEPT a trial whose perf wall window is
# >= <min_window>s. A too-short window means the workload never really ran (e.g.
# the integration framework could not start its embedded etcd), so its counters
# are garbage and must not be averaged in. On a short window we wait <settle>s
# (let any half-started etcd/apiserver release its ports) and retry up to
# <max_tries>. The child's stdout/stderr go to <outfile>.run.log for diagnosis.
# Returns 0 with <outfile> kept on success; on persistent failure removes
# <outfile> and returns 1 (so the trial is simply dropped, never poisoning the
# average).
capture_valid() {
  local out="$1" label="$2" min_window="$3" settle="$4" max_tries="$5"; shift 5
  local log="$out.run.log" try win
  for try in $(seq 1 "$max_tries"); do
    sleep "$settle"
    perf_capture_log "$out" "$log" "$@"
    win="$(perf_window_seconds "$out")"
    if awk -v w="$win" -v m="$min_window" 'BEGIN{exit !(w>=m)}'; then
      echo "  $label ok (window ${win}s, try $try/$max_tries)"
      return 0
    fi
    echo "  $label INVALID: window ${win}s < ${min_window}s (try $try/$max_tries) — workload failed to start; retrying"
    tail -4 "$log" 2>/dev/null | sed 's/^/      | /'
  done
  echo "  $label produced no valid >= ${min_window}s window after $max_tries tries — dropping trial (will not poison the average)"
  rm -f "$out"
  return 1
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
    echo "  scheduler_perf build failed:"; tail -8 "$bin.build.log" 2>/dev/null
    return 0
  fi
  # scheduler_perf also spins up an embedded etcd via the integration framework,
  # so it needs etcd on PATH (handled by RUN_PATH) and is subject to the same
  # failed-start window check as apiserver.
  local min_window="${SCHED_MIN_WINDOW:-2}" settle="${SCHED_SETTLE:-3}" max_tries="${SCHED_MAX_TRIES:-4}"
  echo "==> [$VARIANT] profiling scheduler_perf x$REPS (SchedulingBasic/$SCHED_NODES); valid window >= ${min_window}s"
  local i out
  for i in $(seq 1 "$REPS"); do
    out="$(rep_outfile "$d" "$i")"
    capture_valid "$out" "scheduler_perf run $i/$REPS" "$min_window" "$settle" "$max_tries" bash -c \
      "cd '$KUBE_SRC/test/integration/scheduler_perf' && \
       '$bin' -test.run='^\$' \
         -test.bench='BenchmarkPerfScheduling/SchedulingBasic/$SCHED_NODES' \
         -test.benchtime=1x -perf-scheduling-label-filter=performance"
  done
  echo "  --- scheduler_perf/$VARIANT perf_stat (trial 1 of $REPS) ---"; sed -n '1,40p' "$d/perf_stat.txt" 2>/dev/null
}

# ---- 2) apiserver ----------------------------------------------------------
apiserver() {
  local d="$REPORT_ROOT/apiserver/$VARIANT"; mkdir -p "$d"
  local bin="$BUILD/apiserver_fv.$VARIANT.test"
  echo "==> [$VARIANT] building apiserver_fv.test"
  if ! build_test_bin ./test/integration/apiserver/ "$bin"; then
    echo "  apiserver build failed:"; tail -8 "$bin.build.log" 2>/dev/null
    return 0
  fi
  # The apiserver micro-benchmark runs an EMBEDDED etcd + kube-apiserver. It needs
  # etcd on PATH (handled by RUN_PATH); if etcd can't start (or a prior trial's
  # etcd still holds its ports) the binary exits in a fraction of a second and perf
  # records garbage counters. So we reject any run whose perf window is implausibly
  # short, wait for ports to free, and retry — dropping a trial that never yields a
  # valid window rather than averaging in garbage.
  local bt_secs min_window
  bt_secs="${APISERVER_BENCHTIME%s}"; case "$bt_secs" in ''|*[!0-9.]*) bt_secs=10 ;; esac
  min_window="${APISERVER_MIN_WINDOW:-}"
  if [ -z "$min_window" ]; then
    min_window="$(awk -v b="$bt_secs" 'BEGIN{m=b/2; if(m<3)m=3; print m}')"
  fi
  local settle="${APISERVER_SETTLE:-5}" max_tries="${APISERVER_MAX_TRIES:-4}"
  echo "==> [$VARIANT] profiling apiserver x$REPS (FieldValidation/Post/post-strict-validation); valid window >= ${min_window}s, settle ${settle}s, up to ${max_tries} tries/trial"
  local i out
  for i in $(seq 1 "$REPS"); do
    out="$(rep_outfile "$d" "$i")"
    capture_valid "$out" "apiserver run $i/$REPS" "$min_window" "$settle" "$max_tries" bash -c \
      "'$bin' -test.run='^\$' \
         -test.bench='BenchmarkFieldValidation/Post/post-strict-validation\$' \
         -test.benchtime='$APISERVER_BENCHTIME'"
  done
  echo "  --- apiserver/$VARIANT perf_stat (trial 1 of $REPS) ---"; sed -n '1,40p' "$d/perf_stat.txt" 2>/dev/null
}

# ---- 3) etcd (server built from source, heavy write-mixed load) -------------
etcd_bench() {
  local d="$REPORT_ROOT/etcd/$VARIANT"; mkdir -p "$d"
  local server="$BUILD/etcd-server.$VARIANT"
  # The benchmark load tool and etcdctl are provisioned next to the etcd binary,
  # which may be ETCD_DIR or the directory of the resolved etcd (ETCD_PATH_DIR,
  # e.g. ~/etcd/bin) — they do not always agree. Resolve each across candidates.
  local bench etcdctl
  bench="$(resolve_tool benchmark)"
  etcdctl="$(resolve_tool etcdctl)"
  local ep="127.0.0.1:23790"
  local purl="http://127.0.0.1:23800"
  local curl_="http://127.0.0.1:23790"

  if [ ! -d "$ETCD_SRC/server" ]; then
    echo "  etcd source missing ($ETCD_SRC) — skipping etcd workload."; return 0
  fi
  if [ -z "$bench" ] || [ ! -x "$bench" ]; then
    echo "  etcd benchmark tool missing (looked in ETCD_DIR=$ETCD_DIR, ${ETCD_PATH_DIR:-?}, \$HOME/etcd/bin, PATH) — skipping etcd workload."; return 0
  fi
  if [ -z "$etcdctl" ] || [ ! -x "$etcdctl" ]; then
    echo "  etcdctl missing (looked in ETCD_DIR=$ETCD_DIR, ${ETCD_PATH_DIR:-?}, \$HOME/etcd/bin, PATH) — skipping etcd workload."; return 0
  fi

  echo "==> [$VARIANT] building etcd server from source"
  if ! ( cd "$ETCD_SRC/server" && "$GO" build -o "$server" . ) >"$server.build.log" 2>&1; then
    echo "  etcd server build failed:"; tail -8 "$server.build.log" 2>/dev/null
    return 0
  fi

  local datadir; datadir="$(mktemp -d /dev/shm/crivo-etcd.XXXXXX 2>/dev/null || mktemp -d)"
  echo "==> [$VARIANT] launching etcd server (data-dir=$datadir)"
  "$server" \
    --name crivo-etcd \
    --data-dir "$datadir" \
    --listen-client-urls "$curl_" --advertise-client-urls "$curl_" \
    --listen-peer-urls "$purl" --initial-advertise-peer-urls "$purl" \
    --initial-cluster "crivo-etcd=$purl" \
    --quota-backend-bytes 8589934592 \
    --log-level error >"$d/etcd.server.log" 2>&1 &
  local epid=$!

  # Wait for readiness (up to ~30s).
  local ready=""
  for _ in $(seq 1 60); do
    if ETCDCTL_API=3 "$etcdctl" --endpoints="$ep" endpoint health >/dev/null 2>&1; then
      ready=1; break
    fi
    kill -0 "$epid" 2>/dev/null || break
    sleep 0.5
  done
  if [ -z "$ready" ]; then
    echo "  etcd server did not become healthy:"; tail -8 "$d/etcd.server.log" 2>/dev/null
    kill "$epid" 2>/dev/null; wait "$epid" 2>/dev/null; rm -rf "$datadir"; return 0
  fi

  echo "==> [$VARIANT] driving heavy load (put total=$ETCD_TOTAL conns=$ETCD_CONNS clients=$ETCD_CLIENTS val=$ETCD_VALSIZE), then range reads"
  # Continuous write-heavy + linearizable-range load, looped in the background so
  # perf can attach to the *server* PID over REPS fixed windows. The loop runs
  # until the sentinel file is removed after the last perf window.
  local stop="$d/.loadstop"; : > "$stop"
  (
    while [ -f "$stop" ]; do
      "$bench" --endpoints="$ep" --conns="$ETCD_CONNS" --clients="$ETCD_CLIENTS" \
        put --total="$ETCD_TOTAL" --val-size="$ETCD_VALSIZE" --key-size=32 \
        --sequential-keys --key-space-size="$ETCD_TOTAL" >/dev/null 2>&1
      [ -f "$stop" ] || break
      "$bench" --endpoints="$ep" --conns="$ETCD_CONNS" --clients="$ETCD_CLIENTS" \
        range key --total="$ETCD_TOTAL" --consistency=l >/dev/null 2>&1
    done
  ) &
  local lpid=$!
  sleep 2  # let the load ramp before sampling

  local i out
  for i in $(seq 1 "$REPS"); do
    out="$(rep_outfile "$d" "$i")"
    echo "==> [$VARIANT] profiling etcd server PID=$epid window $i/$REPS for ${ETCD_WINDOW}s"
    perf_capture_pid "$out" "$epid" "$ETCD_WINDOW"
  done

  # Tear down load + server.
  rm -f "$stop"
  kill "$lpid" 2>/dev/null; wait "$lpid" 2>/dev/null
  kill "$epid" 2>/dev/null; wait "$epid" 2>/dev/null
  rm -rf "$datadir"
  echo "  --- etcd/$VARIANT perf_stat (trial 1 of $REPS) ---"; sed -n '1,40p' "$d/perf_stat.txt" 2>/dev/null
}

sched_perf
apiserver
etcd_bench
echo "profile_variant ($VARIANT) complete."
