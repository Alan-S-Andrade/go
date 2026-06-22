#!/usr/bin/env bash
#
# measure_tma.sh -- profile a workload's Top-Down Microarchitecture (TMA L1)
# breakdown plus frontend-relevant MPKI counters with `perf stat`.
#
# Two modes:
#   MODE=cmd  (default)  measure a command:        CMD="..." OUT=dir ./measure_tma.sh LABEL
#   MODE=pid             attach to a live process:  MODE=pid PID=<pid> WINDOW=16 OUT=dir ./measure_tma.sh LABEL
#
# Each TMA L1 component (frontend/backend/bad-spec/retiring) is measured in its
# OWN perf pass: on Skylake the four metric groups together exceed the 8 general
# purpose counters and get multiplexed, which zeroes some components. Separate
# passes keep every group's helper events resident.
#
# Requires passwordless `sudo perf`. Emits one JSON row on stdout (via parse_tma.py).
set -u
LABEL="${1:?usage: measure_tma.sh LABEL}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${OUT:-$HERE/results}"
MODE="${MODE:-cmd}"
D="$OUT/$LABEL"; mkdir -p "$D"

cpu_busy() { awk '/^cpu /{idle=$5+$6;tot=0;for(i=2;i<=NF;i++)tot+=$i;print tot,idle}' /proc/stat; }

# run <outfile> <perf events/metric args...>
run() {
  local out="$1"; shift
  if [ "$MODE" = pid ]; then
    sudo perf stat -x, -o "$out" "$@" -p "${PID:?pid mode needs PID}" -- sleep "${WINDOW:?pid mode needs WINDOW}" >/dev/null 2>&1
  else
    sudo perf stat -x, -o "$out" "$@" -- bash -c "${CMD:?cmd mode needs CMD}" >/dev/null 2>&1
  fi
}

read -r t0 i0 < <(cpu_busy); SECONDS=0
run "$D/tfe.csv" -M tma_frontend_bound -e instructions,cpu-cycles
WIN=$SECONDS; read -r t1 i1 < <(cpu_busy)
UTIL=$(awk -v dt=$((t1-t0)) -v di=$((i1-i0)) 'BEGIN{if(dt>0)printf "%.1f",(1-di/dt)*100;else print 0}')

run "$D/tbe.csv" -M tma_backend_bound
run "$D/tbs.csv" -M tma_bad_speculation
run "$D/trt.csv" -M tma_retiring
run "$D/p2a.csv" -e instructions,L1D.REPLACEMENT,L1-icache-load-misses,LLC-misses,branch-misses,BACLEARS.ANY
run "$D/p2b.csv" -e instructions,DTLB_LOAD_MISSES.MISS_CAUSES_A_WALK,DTLB_STORE_MISSES.MISS_CAUSES_A_WALK,ITLB_MISSES.MISS_CAUSES_A_WALK,DTLB_LOAD_MISSES.WALK_COMPLETED,DTLB_STORE_MISSES.WALK_COMPLETED,ITLB_MISSES.WALK_COMPLETED

# Uncore memory bandwidth is socket-wide (-a); only meaningful in cmd mode.
SECONDS=0
if [ "$MODE" = pid ]; then
  sudo perf stat -a -x, -o "$D/pbw.csv" -e unc_m_cas_count.rd,unc_m_cas_count.wr -p "$PID" -- sleep "$WINDOW" >/dev/null 2>&1
else
  sudo perf stat -a -x, -o "$D/pbw.csv" -e unc_m_cas_count.rd,unc_m_cas_count.wr -- bash -c "$CMD" >/dev/null 2>&1
fi
WINBW=$SECONDS; [ "$WINBW" -lt 1 ] && WINBW=$WIN

python3 "$HERE/parse_tma.py" "$LABEL" "$D" "$WINBW" "$UTIL"
