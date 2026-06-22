#!/usr/bin/env bash
#
# run_all.sh -- run the four frontend-bound Kubernetes benchmarks sequentially
# and capture each one's TMA L1 breakdown with perf, then render the chart.
#
#   1. scheduler_perf  -- BenchmarkPerfScheduling/SchedulingBasic/5000Nodes
#                         (in-process kube-apiserver + scheduler test binary)
#   2. apiserver       -- BenchmarkFieldValidation/Post/post-strict-validation
#                         (in-process kube-apiserver test binary)
#   3. kube-burner     -- ConfigMap churn; profile the live kube-apiserver PID
#   4. clusterloader2  -- ConfigMap load;  profile the live kube-apiserver PID
#
# Prereqs: ./build.sh has run; passwordless `sudo perf`; an etcd binary.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

BIN="${BIN:-$HOME/bin}"
BUILD="${BUILD:-$HOME/.cache/crivo-frontend}"
OUT="${OUT:-$HERE/results}"
ETCD_DIR="${ETCD_DIR:-$HOME/etcd/bin}"           # dir containing the etcd binary
KIND_NAME="${KIND_NAME:-crivo-bench}"
KEEP_CLUSTER="${KEEP_CLUSTER:-0}"
export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
export PATH="$BIN:$ETCD_DIR:$PATH"
mkdir -p "$OUT"

command -v etcd  >/dev/null || { echo "etcd not found on PATH (set ETCD_DIR)"; exit 1; }
command -v perf  >/dev/null || { echo "perf not found"; exit 1; }

echo "############ 1/4 scheduler_perf ############"
CMD="cd '$BUILD/kubernetes/test/integration/scheduler_perf' && '$BUILD/sched_perf.test' \
  -test.run='^\$' -test.bench='BenchmarkPerfScheduling/SchedulingBasic/5000Nodes' \
  -test.benchtime=1x -perf-scheduling-label-filter=performance" \
  MODE=cmd OUT="$OUT" "$HERE/measure_tma.sh" scheduler_perf | tee "$OUT/scheduler_perf.json"

echo "############ 2/4 apiserver ############"
CMD="'$BUILD/apiserver_fv.test' -test.run='^\$' \
  -test.bench='BenchmarkFieldValidation/Post/post-strict-validation\$' -test.benchtime=10s" \
  MODE=cmd OUT="$OUT" "$HERE/measure_tma.sh" apiserver | tee "$OUT/apiserver.json"

echo "############ kind cluster ############"
if ! kind get clusters 2>/dev/null | grep -qx "$KIND_NAME"; then
  kind create cluster --name "$KIND_NAME" --wait 120s
fi
APID="$(pgrep -f 'kube-apiserver --advertise' | head -1)"
echo "kube-apiserver host PID = $APID"

echo "############ 3/4 kube-burner ############"
nohup kube-burner init -c "$HERE/kube-burner/kb-config.yaml" >"$OUT/kube-burner.log" 2>&1 &
disown; sleep 12
MODE=pid PID="$APID" WINDOW=16 OUT="$OUT" "$HERE/measure_tma.sh" kube-burner | tee "$OUT/kube-burner.json"

echo "############ 4/4 clusterloader2 ############"
nohup timeout 230 clusterloader --testconfig="$HERE/clusterloader2/config.yaml" \
  --provider=kind --kubeconfig="$KUBECONFIG" --v=0 --report-dir="$OUT/cl2report" \
  --nodes=1 --k8s-clients-number=12 >"$OUT/clusterloader2.log" 2>&1 &
disown; sleep 18
MODE=pid PID="$APID" WINDOW=16 OUT="$OUT" "$HERE/measure_tma.sh" clusterloader2 | tee "$OUT/clusterloader2.json"

if [ "$KEEP_CLUSTER" != 1 ]; then
  echo "############ tearing down kind cluster ############"
  kind delete cluster --name "$KIND_NAME" || true
fi

echo "############ chart ############"
python3 "$HERE/make_chart.py"
echo "Done. See $OUT/tma_breakdown.png and $OUT/metrics.csv"
