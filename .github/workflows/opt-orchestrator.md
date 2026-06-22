---
name: Opt Orchestrator
description: Orchestrator agent of the Opt multi-agent pipeline. Runs on completion of the Opt Benchmark, reads the machine-readable status.json + perf report, and decides the next action (RETRY the producer with a distilled error, ACCEPT, REJECT, or ESCALATE). Writes a decision.json that the deterministic opt-act workflow executes.
on:
  # Dispatched by opt-benchmark.yml at the end of its run (workflow_dispatch,
  # not workflow_run on the Benchmark). The chain producer -> fuzzer -> benchmark ->
  # orchestrator -> act is 4 workflow_run hops, and GitHub only auto-triggers ~3, so
  # the final act run was silently dropped. The benchmark dispatches us instead;
  # workflow_dispatch is exempt from the GITHUB_TOKEN recursion guard, so our
  # completion still emits the workflow_run that drives opt-act.
  workflow_dispatch:
    inputs:
      bench_run_id:
        description: "Opt Benchmark run ID that holds the opt-results artifact"
        required: true
        type: string
      bench_conclusion:
        description: "Conclusion of the dispatching benchmark run (success/failure)"
        required: false
        type: string
        default: "unknown"
permissions:
  contents: read
  actions: read
engine: copilot
runs-on: ubuntu-latest
strict: false
timeout-minutes: 30
# Inert non-system safe output to suppress gh-aw's auto-injected create-issue — the
# orchestrator emits its decision via decision.json; the opt-act workflow files
# any issue deterministically.
safe-outputs:
  upload-artifact:
    max-uploads: 1
network:
  allowed:
    - defaults
    - github
tools:
  bash:
    - ":*"
pre-steps:
  - name: Download the benchmark results
    id: dl
    uses: actions/download-artifact@v4
    with:
      name: opt-results
      path: /tmp/opt-results
      run-id: ${{ inputs.bench_run_id }}
      github-token: ${{ github.token }}
    continue-on-error: true
  - name: Stage results for the agent
    env:
      BENCH_CONCLUSION: ${{ inputs.bench_conclusion }}
      BENCH_RUN_ID: ${{ inputs.bench_run_id }}
    run: |
      set -euo pipefail
      mkdir -p /tmp/opt
      # upload-artifact@v4 preserves source paths under the download dir; locate robustly.
      find /tmp/opt-results -type f 2>/dev/null | sed 's,^,  ,' || true
      SJSON="$(find /tmp/opt-results -type f -name status.json | head -1 || true)"
      REPORT="$(find /tmp/opt-results -type f -name issue_body.md | head -1 || true)"
      PATCH="$(find /tmp/opt-results -type f -name patch.diff | head -1 || true)"
      [ -n "$SJSON" ]  && cp "$SJSON"  /tmp/opt/status.json    || echo '{"ok":false,"failed_phase":"no_results","attempt":1,"max_retries":5,"spec_file":"unknown","error_log":"The benchmark produced no status.json (benchmark conclusion: '"$BENCH_CONCLUSION"')."}' > /tmp/opt/status.json
      [ -n "$REPORT" ] && cp "$REPORT" /tmp/opt/report.md       || echo "(no report)" > /tmp/opt/report.md
      [ -n "$PATCH" ]  && cp "$PATCH"  /tmp/opt/prev_patch.diff || : > /tmp/opt/prev_patch.diff
      echo "$BENCH_RUN_ID" > /tmp/opt/bench_run_id.txt
      echo "=== status.json ==="; cat /tmp/opt/status.json
post-steps:
  - name: Validate decision (fallback to ESCALATE)
    if: always()
    run: |
      set -uo pipefail
      mkdir -p /tmp/opt
      DEC=/tmp/opt/decision.json
      if [ ! -s "$DEC" ] || ! python3 -c "import json,sys; d=json.load(open('$DEC')); assert d.get('action') in ('RETRY','ACCEPT','REJECT','ESCALATE')" 2>/dev/null; then
        echo "⚠ No valid decision.json from the agent — writing fallback ESCALATE."
        python3 - <<'PY'
      import json
      try:
          s = json.load(open('/tmp/opt/status.json'))
      except Exception:
          s = {}
      json.dump({
        "action": "ESCALATE",
        "attempt": s.get("attempt", 1),
        "next_attempt": s.get("attempt", 1) + 1,
        "reason": "Orchestrator agent did not emit a valid decision.json; escalating for human review.",
        "error_context": (s.get("error_log") or "")[:4000],
        "issue_title": "[opt] Pipeline escalation — orchestrator produced no decision",
        "issue_body": "The Opt orchestrator agent did not produce a valid decision. See the benchmark report for details.",
      }, open('/tmp/opt/decision.json','w'), indent=2)
      PY
      fi
      echo "=== decision.json ==="; cat "$DEC"
  - name: Bundle decision + context for opt-act
    if: always()
    run: |
      set -euo pipefail
      mkdir -p /tmp/opt-decision
      cp /tmp/opt/decision.json     /tmp/opt-decision/decision.json
      cp /tmp/opt/status.json       /tmp/opt-decision/status.json     2>/dev/null || true
      cp /tmp/opt/prev_patch.diff   /tmp/opt-decision/prev_patch.diff 2>/dev/null || true
      cp /tmp/opt/report.md         /tmp/opt-decision/report.md       2>/dev/null || true
  - name: Upload decision bundle
    if: always()
    uses: actions/upload-artifact@v4
    with:
      name: opt-decision
      path: /tmp/opt-decision/
      if-no-files-found: ignore
---

# 🧭 Opt Orchestrator — Pipeline Decision

You are the orchestrator of a multi-agent Go-compiler optimization pipeline. A
**producer agent** implemented an SSA optimization from a spec; a deterministic
**benchmark** then applied the patch on a real-PMU machine, built baseline + patched
compilers, ran validation gates, and measured perf under load across several
frontend-bound workloads: **HotelReservation** (DeathStarBench, under wrk2 load)
plus the compiler-sensitive Kubernetes benchmarks **scheduler_perf** and
**apiserver** (integration-test binaries rebuilt with the compiler under test). The
live-cluster kube-burner / clusterloader2 workloads are intentionally excluded — they
profile a prebuilt kind apiserver, not the compiler under test.

Your job: read the benchmark outcome and **decide the single next action**. You do
**not** execute it — you write a `decision.json` file that a separate deterministic
workflow carries out.

## Step 1: Read the benchmark outcome

```bash
set -euo pipefail
echo "=== status.json ==="
cat /tmp/opt/status.json
echo
echo "=== perf/gates report (first 200 lines) ==="
head -200 /tmp/opt/report.md 2>/dev/null || echo "(no report)"
```

Key fields in `status.json`:
- `ok` — true only if the patch applied, the patched compiler built, gates ran, and
  perf was collected.
- `failed_phase` — `none` | `no_patch` | `empty_patch` | `apply` | `fuzz_break` | `build`.
- `attempt` / `max_retries` — the current attempt and the retry budget.
- `error_log` — the apply/compile error (when failed).
- `gates` — style / vet / security / race / tests, plus `bce_baseline` / `bce_patched`.
- `head_sha` — the producer's commit SHA the patch was built on (used by opt-act
  to open the PR on ACCEPT).
- `expectation` — the **authoritative** spec-declared expected-gains gate. The spec
  states what success means (e.g. "Branch MPKI improves by ≥ +0.5%"); this gate
  checks *precisely* those declared gains against the measured per-instruction MPKI.
  Fields: `verdict` (`ACCEPT` / `REJECT` / `NONE`), `mode` (`all` / `any`), `reason`,
  and a per-metric `checks` list. `NONE` means the spec declared no expected gains —
  only then do you fall back to `frontend_score`.
- `frontend_score` — the tiered frontend verdict (**fallback only**, used when
  `expectation.verdict == "NONE"`). This is now an **aggregate across all measured
  workloads** (HotelReservation + scheduler_perf + apiserver), each scored
  baseline-vs-patched and combined with equal weight per workload. Fields: `verdict`
  (`ACCEPT`/`NEUTRAL`/`REJECT`), `weighted_score` (positive = patched faster),
  `ipc_improvement_pct` (T0, the dominant signal), per-tier/per-metric detail, plus
  `workloads` and `per_benchmark` (each workload's individual verdict/IPC). The
  aggregate is forced to `REJECT` if **any single workload** regressed (so a
  per-workload IPC regression is never masked by the mean). Work-normalized and
  noise-banded, so it does **not** flag run-to-run jitter as a regression.
- `benchmarks` — convenience list mirroring `frontend_score.per_benchmark`: one
  entry per measured workload with its `name`, `verdict`, `ipc_improvement_pct`, and
  `weighted_score`. Quote the per-workload verdicts in your `issue_body`.

## Step 2: Decide

Apply this policy:

1. **Benchmark failed** (`ok == false`, `failed_phase` is `apply`/`fuzz_break`/`build`/`empty_patch`/`no_patch`):
   - If `attempt < max_retries` → **RETRY**. Distill `error_log` into a short, concrete
     `error_context` (the key compiler/apply error and the likely cause) that will help
     the producer fix it on the next attempt. Do not include the whole log — extract the
     decisive lines. For `fuzz_break`, the `error_log` contains the break `kind`
     (compile_hang / compile_ice / runtime_hang / runtime_fail / miscompile) and a
     minimized Go repro — quote the repro and the kind so the producer makes the new
     optimization reasoning sound (or correctly bounded/terminating) for that case.
   - If `attempt >= max_retries` → **ESCALATE** (retry budget exhausted).

2. **Benchmark succeeded** (`ok == true`): the `expectation` gate is authoritative.
   - **REJECT** if a *blocking* correctness gate fails — `vet=FAIL`, `race=FAIL`, or
     `tests=FAIL`.
   - Otherwise let `E = expectation.verdict`:
     - If `E == "ACCEPT"` → **ACCEPT**. The spec's declared expected gains were met;
       opt-act will open a PR against `main` from `head_sha`. Lead `issue_body`
       with the satisfied expectation `checks` and `reason`.
     - If `E == "REJECT"` → **REJECT**. The declared expected gains were not met
       (a required metric did not improve enough, or could not be measured). Quote
       the failing `checks` in `issue_body`.
     - If `E == "NONE"` (spec declared no expected gains) → fall back to
       `frontend_score`: **REJECT** if `frontend_score.verdict == "REJECT"`,
       otherwise **ACCEPT** (treat `ACCEPT`/`NEUTRAL`, and a `null` score, as
       acceptable — do **not** reject on jitter, on a `style` warning, or on a tiny
       BCE-count wiggle).
   - Either way the result is terminal. ACCEPT additionally opens a PR; REJECT just
     files the report issue.

## Step 3: Write the decision

Write **exactly** this JSON to `/tmp/opt/decision.json` (valid JSON, no extra text):

```bash
cat > /tmp/opt/decision.json <<'JSON'
{
  "action": "RETRY | ACCEPT | REJECT | ESCALATE",
  "attempt": <current attempt int>,
  "next_attempt": <attempt + 1 int>,
  "reason": "<one or two sentences explaining the decision>",
  "error_context": "<RETRY only: distilled, actionable error for the producer; otherwise empty>",
  "issue_title": "<terminal actions (ACCEPT/REJECT/ESCALATE): a concise issue title>",
  "issue_body": "<terminal actions: your verdict and rationale in markdown; the full perf report is appended automatically>"
}
JSON
```

Rules:
- Emit ONE action only. Copy `attempt`/`max_retries` from `status.json`.
- For RETRY: fill `error_context` (keep under ~3000 characters); leave issue fields empty.
- For ACCEPT/REJECT/ESCALATE: fill `issue_title` + `issue_body`; leave `error_context` empty.
- Then print the file with `cat /tmp/opt/decision.json` and stop.
