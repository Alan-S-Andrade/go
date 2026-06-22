# Frontend-bound Kubernetes benchmarks

A deployment for measuring the **Top-Down Microarchitecture Analysis (TMA
Level-1)** breakdown of four open-source, frontend-bound Kubernetes Go
workloads. These large-code-footprint control-plane programs stress the CPU
*frontend* (instruction fetch/decode: L1i, iTLB, BTB) far more than the Go
microbenchmarks, making them the realistic targets for the opt
frontend-tiered verdict score (`.github/opt/scripts/frontend_tiered_score.py`).

Measured on a **Xeon Gold 6140 (Skylake-SP), perf 6.8.12**, binaries built
with the crivo `go1.27-devel` fork.

## The four benchmarks

| Benchmark | Driver | What is profiled | Workload |
|---|---|---|---|
| **scheduler_perf** | `go test -bench` | in-process kube-apiserver + scheduler | `BenchmarkPerfScheduling/SchedulingBasic/5000Nodes` (schedule 1000 pods over 5000 nodes) |
| **apiserver** | `go test -bench` | in-process kube-apiserver | `BenchmarkFieldValidation/Post/post-strict-validation` (POST + strict field validation) |
| **kube-burner** | [kube-burner](https://github.com/kube-burner/kube-burner) | live `kube-apiserver` PID | ConfigMap churn against a `kind` cluster |
| **clusterloader2** | [perf-tests/clusterloader2](https://github.com/kubernetes/perf-tests) | live `kube-apiserver` PID | ConfigMap create/delete load against a `kind` cluster |

The first two run as self-contained integration-test binaries (in-process
apiserver, external etcd). The last two drive a real `kind` cluster and `perf`
attaches to the host PID of `kube-apiserver` during the load.

## Results (TMA Level-1)

![TMA breakdown](results/tma_breakdown.png)

| Metric | scheduler_perf | apiserver | kube-burner | clusterloader2 |
|---|---|---|---|---|
| IPC | 0.79 | 1.27 | 0.98 | 1.02 |
| **Frontend Bound %** | **37.1** | **27.1** | **39.8** | **43.0** |
| Backend Bound % | 24.7 | 29.5 | 27.8 | 21.0 |
| Retiring % | 25.1 | 33.6 | 25.3 | 27.0 |
| Bad Speculation % | 10.3 | 8.7 | 10.2 | 10.0 |
| L1 I-cache MPKI | 29.1 | 15.4 | 47.4 | 44.1 |
| BTB MPKI | 21.0 | 7.0 | 18.5 | 18.1 |
| Branch-pred MPKI | 5.6 | 2.9 | 6.5 | 5.9 |

All four are frontend-bound (27–43% of pipeline slots). The live apiserver under
request load (kube-burner / clusterloader2) is the most frontend-bound, with the
highest L1i MPKI. Full numbers in [`results/metrics.csv`](results/metrics.csv).

## Layout

```
build.sh            provision: kubectl, kind, kube-burner, clusterloader2,
                    and the scheduler_perf / apiserver test binaries
run_all.sh          run + perf-profile all four, then render the chart
measure_tma.sh      per-workload perf harness (cmd-mode and pid-mode)
parse_tma.py        perf CSV -> single TMA + MPKI JSON row
make_chart.py       stacked TMA bar chart + metrics.csv
kube-burner/        ConfigMap churn config + template
clusterloader2/     ConfigMap load config + template
results/            measured JSON, metrics.csv, tma_breakdown.png
```

## Usage

```bash
cd .github/opt/benchmarks/frontend

# 1. provision tools + build test binaries with the go fork
GO=/path/to/go-fork/bin/go ./build.sh

# 2. run + profile all four (needs passwordless `sudo perf` and an etcd binary)
ETCD_DIR=/path/to/etcd/bin ./run_all.sh
# -> results/tma_breakdown.png, results/metrics.csv, results/<app>.json
```

### Why each TMA component is measured in its own perf pass

On Skylake the four TMA L1 metric groups together need more events than the 8
available general-purpose counters, so measuring them at once forces
multiplexing that zeroes some components (Retiring / Bad-Speculation read 0%).
`measure_tma.sh` therefore runs `tma_frontend_bound`, `tma_backend_bound`,
`tma_bad_speculation` and `tma_retiring` in **separate** passes; the four
components sum to ~100% (small residual is independent-pass rounding).

### Notes

- Memory-bandwidth (uncore IMC CAS) is socket-wide; it is only meaningful for
  the command-mode benchmarks, and reads ~0 when attached to a single PID.
- `run_all.sh` tears the `kind` cluster down at the end; set `KEEP_CLUSTER=1`
  to keep it.

## Use in the opt compiler-optimization pipeline

The `opt-benchmark.yml` workflow tests the patched Go compiler across multiple
workloads and folds them into one verdict. The workloads that are **built with the
compiler under test** isolate a baseline-vs-patched compiler difference:

| Benchmark | In pipeline verdict? | Why |
|---|---|---|
| **scheduler_perf** | ✅ yes | test binary built with `GOTOOLCHAIN=local` (the fork) |
| **apiserver** | ✅ yes | test binary built with `GOTOOLCHAIN=local` (the fork) |
| **etcd** | ✅ yes | server rebuilt from source with the fork, profiled under a heavy `benchmark` write+range load |
| kube-burner | ❌ no | profiles the live kind `kube-apiserver` (prebuilt, not our compiler) |
| clusterloader2 | ❌ no | profiles the live kind `kube-apiserver` (prebuilt, not our compiler) |

The pipeline-only helpers keep this separate from the TMA-characterization flow
above:

```
provision_pipeline.sh   ensure etcd (prebuilt + source + benchmark tool) and a
                        kubernetes source checkout (idempotent)
profile_variant.sh      build sched_perf/apiserver/etcd with ONE compiler variant
                        and perf-profile each (same events as HotelReservation) ->
                        $REPORT_ROOT/<bench>/<variant>/perf_stat.txt
```

In addition to the PMU verdict, `opt-benchmark.yml` runs
`../../scripts/asm_instruction_delta.py`, which disassembles the baseline and patched
benchmark binaries with `go tool objdump` and counts the optimization's *targeted*
instructions (the spec's `optimization_firing.forbidden_patterns`). It reports, per
instruction class, the **actual** reduction (`baseline − patched`) versus the
**expected/ideal** reduction (the spec's optional `optimization_firing.expected_reductions`,
defaulting to full elimination), plus the delta and an `any_regression` flag if a
targeted instruction class grew. This is assembly-level evidence that the optimization
actually fired in the real binaries, complementing the PMU measurement.

For etcd specifically, `profile_variant.sh` rebuilds the etcd **server** from source
with the variant's compiler, launches it single-node, drives a high-concurrency
`benchmark put` write phase followed by a `benchmark range` read phase, and attaches
`perf stat` to the **server PID** for a fixed window (tunable via `ETCD_CONNS`,
`ETCD_CLIENTS`, `ETCD_TOTAL`, `ETCD_VALSIZE`, `ETCD_WINDOW`).

The pipeline runs `profile_variant.sh` once for `baseline` and once for `patched`,
scores each workload with `../../scripts/frontend_tiered_score.py`, then merges
HotelReservation + scheduler_perf + apiserver + etcd with
`../../scripts/aggregate_frontend_scores.py` into a single aggregate
`frontend_score.json` (same schema the expectation gate + orchestrator already
consume). The aggregate is the **geometric mean of each metric's per-workload ratio**
(`patched/baseline` oriented so higher = better), converted back to an
`improvement_pct` and fed through the same IPC-led tiered scoring. The aggregate is
forced to **REJECT** if any single workload regresses.

**Suite-coverage gate.** The pipeline declares all four workloads as *expected*
(`opt-benchmark.yml` passes `--expected <name>` for each plus `--require-coverage`,
gated by `REQUIRE_FULL_SUITE`, default `true`). If any expected workload fails to
build/provision/profile it is reported in `missing_workloads` / `coverage_complete`,
and the aggregate verdict is **forced to REJECT** (`incomplete_coverage: true`) — so an
optimization can never be ACCEPTED having only been measured on a subset (e.g.
HotelReservation alone). The orchestrator treats incomplete coverage as an
infrastructure gap and **ESCALATEs** (unless another signal already REJECTs), so a
maintainer re-runs once the workload is fixed rather than silently accepting a partial
result. Set `REQUIRE_FULL_SUITE=false` to restore the old graceful-degrade behavior,
where missing workloads are simply dropped and the aggregate falls back to whatever ran
(HotelReservation-only in the worst case).

