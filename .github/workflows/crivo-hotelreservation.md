---
name: Crivo HotelReservation E2E Pipeline
description: End-to-end pipeline that reads a Crivo spec, implements the Go compiler optimization, builds DeathStarBench HotelReservation with both stock and patched compilers, runs under load with wrk2, and compares microarchitectural perf stat counters
on:
  workflow_dispatch:
    inputs:
      spec_file:
        description: "Crivo spec YAML file to use (e.g., bce_nondom_prove.yaml)"
        required: true
        type: string
      go_branch:
        description: "Branch of the Go fork to use (leave empty to use default/master)"
        required: false
        type: string
      wrk2_rps:
        description: "wrk2 request rate (requests per second)"
        required: false
        type: string
        default: "1500000"
      wrk2_duration:
        description: "wrk2 load duration in seconds (e.g., 60)"
        required: false
        type: string
        default: "60"
      wrk2_threads:
        description: "wrk2 thread count"
        required: false
        type: string
        default: "80"
      perf_repeat:
        description: "Number of perf stat repetitions"
        required: false
        type: string
        default: "5"
permissions:
  contents: read
engine: copilot
# Raise the AWF effective-token cap (default 25M). Implementing a non-trivial SSA
# optimization on the Go compiler exhausts the 25M budget mid-edit (observed:
# "429 Maximum effective tokens exceeded (25151851 / 25000000)"), so the agent's
# patch is left partial/unformatted. 75M gives headroom to finish + gofmt + add a
# test fixture. enableTokenSteering (warnings at 80/90/95/99%) is already on.
max-effective-tokens: 75000000
# The agent job only EDITS Go source — it does no building or benchmarking — so it
# runs on a GitHub-hosted runner (gh-aw's firewall sandbox works there). It uploads
# the resulting source patch as the `crivo-hr-patch` artifact. The deterministic
# build + HotelReservation perf benchmark (which needs a real hardware PMU for
# `sudo perf stat`) runs in the companion `crivo-hr-benchmark.yml` workflow on the
# self-hosted crivo-pmu runner, triggered on this workflow's completion.
runs-on: ubuntu-latest
strict: false
timeout-minutes: 180
network:
  allowed:
    - defaults
    - github
    - go
    - python
tools:
  bash:
    - ":*"
  edit:
# ---------------------------------------------------------------------------
# DETERMINISTIC SETUP (runs as plain shell, NOT through the agent/model).
# pre-steps run before checkout: install the toolchain and clone external repos.
# This keeps expensive, scriptable work out of the agent's token budget so the
# run stays well under the Copilot API effective-token cap.
# ---------------------------------------------------------------------------
pre-steps:
  - name: Bootstrap spec-parsing toolchain
    run: |
      set -euo pipefail
      # The agent only reads the Crivo spec and edits Go source, so it needs just
      # pyyaml to parse the spec. All building, gates, wrk2, DeathStarBench, and
      # perf are performed by the companion crivo-hr-benchmark workflow on the
      # self-hosted PMU runner.
      python3 -m venv /tmp/crivo-venv
      source /tmp/crivo-venv/bin/activate
      pip install --quiet pyyaml
      echo "✅ Bootstrap complete."
# ---------------------------------------------------------------------------
# CAPTURE (runs as plain shell AFTER the agent finishes its edit). The agent does
# NOT build, test, or benchmark. We only snapshot its source patch and upload it as
# an artifact; the companion crivo-hr-benchmark workflow (self-hosted PMU runner)
# applies the patch, builds both compilers, and runs the HotelReservation perf
# benchmark.
# ---------------------------------------------------------------------------
post-steps:
  - name: Snapshot the agent's patch
    # Run even if the Copilot CLI step was killed by the effective-token rail —
    # the agent's source edits are already written to the workspace, so we still
    # capture and benchmark them.
    if: always()
    env:
      SPEC_FILE: ${{ inputs.spec_file }}
      GO_BRANCH: ${{ inputs.go_branch }}
      WRK2_RPS: ${{ inputs.wrk2_rps }}
      WRK2_THREADS: ${{ inputs.wrk2_threads }}
      WRK2_DURATION: ${{ inputs.wrk2_duration }}
      HEAD_SHA: ${{ github.sha }}
      AGENT_RUN_ID: ${{ github.run_id }}
      ACTOR: ${{ github.actor }}
    run: |
      set -euo pipefail
      cd "$GITHUB_WORKSPACE"
      mkdir -p /tmp/crivo-hr

      echo "=== Snapshotting the agent's source patch ==="
      # Diff against the base SHA the run started on, NOT just the working-tree
      # diff: on a clean finish the agent COMMITS its edit (so `git diff` is empty),
      # while on an interrupted run the edit is left uncommitted. Staging everything
      # and diffing against $HEAD_SHA captures committed + staged + untracked changes
      # in both cases.
      git add -A
      if git rev-parse -q --verify "$HEAD_SHA^{commit}" >/dev/null 2>&1; then
          git diff --cached "$HEAD_SHA" > /tmp/crivo-hr/patch.diff || true
      else
          git diff --cached > /tmp/crivo-hr/patch.diff || true
      fi
      git reset -q
      echo "Patch size: $(wc -l < /tmp/crivo-hr/patch.diff) lines"

      # workflow_run events carry no dispatch inputs, so propagate them (plus the
      # source SHA) to the companion crivo-hr-benchmark workflow via the artifact.
      {
        echo "SPEC_FILE=$SPEC_FILE"
        echo "GO_BRANCH=$GO_BRANCH"
        echo "WRK2_RPS=$WRK2_RPS"
        echo "WRK2_THREADS=$WRK2_THREADS"
        echo "WRK2_DURATION=$WRK2_DURATION"
        echo "HEAD_SHA=$HEAD_SHA"
        echo "AGENT_RUN_ID=$AGENT_RUN_ID"
        echo "ACTOR=$ACTOR"
      } > /tmp/crivo-hr/benchmark-inputs.env
      echo "--- benchmark-inputs.env ---"; cat /tmp/crivo-hr/benchmark-inputs.env

  - name: Upload patch for the benchmark workflow
    if: always()
    uses: actions/upload-artifact@v4
    with:
      name: crivo-hr-patch
      path: |
        /tmp/crivo-hr/patch.diff
        /tmp/crivo-hr/benchmark-inputs.env
      if-no-files-found: ignore
---

# 🏨 Crivo HotelReservation — Compiler Patch Implementation

You are a Go compiler engineer. Your **only** job in this workflow is to read a
Crivo optimization spec and implement the described SSA optimization by editing
source files. **Do not build, test, run benchmarks, or run perf** — all of that
is performed automatically by deterministic scripts after you finish. Running
builds or benchmarks yourself wastes the token budget and is unnecessary.

## Context

- **Spec file**: ${{ inputs.spec_file }}
- **Go branch**: ${{ inputs.go_branch }}
- **Repository**: ${{ github.repository }}

A Python environment with `pyyaml` (at `/tmp/crivo-venv`) has been set up for you
to parse the spec. The Crivo specs are vendored into this repository under
`.github/crivo/specs/`. You only edit Go source — building and benchmarking happen
automatically afterward on a separate self-hosted runner.

## Step 1: Read and parse the spec

Locate and read the spec, then extract the key fields:

```bash
set -euo pipefail
SPEC_FILE="$GITHUB_WORKSPACE/.github/crivo/specs/${{ inputs.spec_file }}"
if [ ! -f "$SPEC_FILE" ]; then
    echo "ERROR: Spec not found: ${{ inputs.spec_file }}"
    ls "$GITHUB_WORKSPACE/.github/crivo/specs/" 2>/dev/null
    exit 1
fi
echo "Spec: $SPEC_FILE"
cat "$SPEC_FILE"
```

```bash
set -euo pipefail
source /tmp/crivo-venv/bin/activate 2>/dev/null || true
python3 -c "
import yaml, json
spec = yaml.safe_load(open('$SPEC_FILE'))
print(json.dumps({
    'name': spec.get('name','unknown'),
    'kind': spec.get('kind','unknown'),
    'target_file': spec.get('goal',{}).get('target_file',''),
    'context_functions': spec.get('goal',{}).get('context_functions',[]),
    'allowed_files': spec.get('allowed_files',[]),
    'forbidden_files': spec.get('forbidden_files',[]),
}, indent=2))
"
```

Read the `goal.description` and `optimization_firing.proof_hint` carefully —
they describe exactly what optimization to implement and how it should fire.

## Step 2: Study the target

Read the target file and the context functions named in the spec (use the
`view`/`grep` capabilities and `wc -l`/`grep -n "^func "` to orient yourself).
Identify precisely where the optimization belongs.

## Step 3: Implement the optimization

Use the `edit` tool to make surgical changes **only** to files listed in
`allowed_files`. **Never** modify files in `forbidden_files`. Follow Go compiler
SSA conventions:

- `f.newSparseSet` / `f.retSparseSet` for block tracking
- Preserve `v.Pos` on all new/modified values
- Gate debug output behind `if f.pass.debug > 0 { f.Warnl(...) }`
- Thread memory correctly for loads/stores

If the spec also calls for a test fixture, create it at the path the spec
specifies.

## Step 4: Stop

Once your edits are complete, **stop**. Do not attempt to build, run `make.bash`,
run tests, or run benchmarks. Automated workflows (a patch-capture post-step here,
then the self-hosted `crivo-hr-benchmark` workflow) will automatically:

1. Build the baseline (unpatched) and patched compilers
2. Run all validation gates (style, vet, govulncheck, race, SSA tests, BCE counts)
3. Build the HotelReservation microservices with both compilers
4. Drive load with wrk2 while collecting `perf stat` hardware counters
5. Generate the comparison report and file a GitHub issue with the results

Briefly summarize the change you made (which files, what the optimization does)
and finish.
