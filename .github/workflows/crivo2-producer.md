---
name: Crivo2 Producer
description: Producer agent of the Crivo2 multi-agent pipeline. Reads a Crivo spec (and, on a retry, the previous failing patch + build error) and implements the Go compiler SSA optimization by editing source. Uploads the resulting patch as the crivo2-patch artifact for the self-hosted PMU benchmark.
on:
  workflow_dispatch:
    inputs:
      spec_file:
        description: "Crivo spec YAML file under .github/crivo/specs/ (e.g., bce_nondom_prove.yaml)"
        required: true
        type: string
      attempt:
        description: "Attempt number (1 = first try; >1 = orchestrator-driven repair retry)"
        required: false
        type: string
        default: "1"
      max_retries:
        description: "Max producer retries before the orchestrator escalates"
        required: false
        type: string
        default: "5"
      error_context:
        description: "On a retry: the build/apply error to fix (empty on first attempt)"
        required: false
        type: string
        default: ""
      prev_patch:
        description: "On a retry: the previous failing patch.diff (empty on first attempt)"
        required: false
        type: string
        default: ""
      wrk2_rps:
        description: "wrk2 request rate (requests per second)"
        required: false
        type: string
        default: "1500000"
      wrk2_duration:
        description: "wrk2 load duration in seconds"
        required: false
        type: string
        default: "60"
      wrk2_threads:
        description: "wrk2 thread count"
        required: false
        type: string
        default: "80"
permissions:
  contents: read
engine: copilot
# Implementing a non-trivial SSA optimization exhausts the default 25M effective-token
# budget mid-edit ("429 Maximum effective tokens exceeded"); 75M gives headroom.
max-effective-tokens: 75000000
# The producer only EDITS Go source — no building/benchmarking — so it runs on a
# GitHub-hosted runner. It uploads the patch as `crivo2-patch`; the self-hosted PMU
# benchmark (crivo2-benchmark.yml) applies + builds + perf-measures it.
runs-on: ubuntu-latest
strict: false
timeout-minutes: 180
# Suppress gh-aw's auto-injected create-issue: it is auto-enabled unless a NON-system
# safe output is configured. The producer files no issues (only the orchestrator does)
# and the agent never emits this output, so it is an inert suppressor.
safe-outputs:
  upload-artifact:
    max-uploads: 1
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
pre-steps:
  - name: Bootstrap spec-parsing toolchain
    run: |
      set -euo pipefail
      python3 -m venv /tmp/crivo-venv
      source /tmp/crivo-venv/bin/activate
      pip install --quiet pyyaml
      echo "✅ Bootstrap complete."
  - name: Stage repair context (retries only)
    # Pass dispatch inputs via env (never inline ${{ }} in run:) and write them to
    # files the agent reads. On the first attempt these are empty → fresh implementation.
    env:
      ERROR_CONTEXT: ${{ inputs.error_context }}
      PREV_PATCH: ${{ inputs.prev_patch }}
      ATTEMPT: ${{ inputs.attempt }}
      MAX_RETRIES: ${{ inputs.max_retries }}
    run: |
      set -euo pipefail
      mkdir -p /tmp/crivo2
      printf '%s' "$ERROR_CONTEXT" > /tmp/crivo2/error_context.txt
      printf '%s' "$PREV_PATCH"   > /tmp/crivo2/prev_patch.diff
      echo "${ATTEMPT:-1}"     > /tmp/crivo2/attempt.txt
      echo "${MAX_RETRIES:-5}" > /tmp/crivo2/max_retries.txt
      if [ -s /tmp/crivo2/error_context.txt ]; then
        echo "🔁 REPAIR MODE — attempt ${ATTEMPT:-?}/${MAX_RETRIES:-?}"
        echo "--- error_context (first 30 lines) ---"; head -30 /tmp/crivo2/error_context.txt
        echo "--- prev_patch size: $(wc -l < /tmp/crivo2/prev_patch.diff) lines ---"
      else
        echo "🆕 FRESH MODE — attempt ${ATTEMPT:-1}"
      fi
post-steps:
  - name: Snapshot the agent's patch
    # Run even if the Copilot step was killed by the effective-token rail — the
    # agent's edits are already on disk, so we still capture them. Diff against the
    # base SHA so a clean finish (agent commits its edit) is captured too.
    if: always()
    env:
      SPEC_FILE: ${{ inputs.spec_file }}
      ATTEMPT: ${{ inputs.attempt }}
      MAX_RETRIES: ${{ inputs.max_retries }}
      WRK2_RPS: ${{ inputs.wrk2_rps }}
      WRK2_THREADS: ${{ inputs.wrk2_threads }}
      WRK2_DURATION: ${{ inputs.wrk2_duration }}
      HEAD_SHA: ${{ github.sha }}
      PRODUCER_RUN_ID: ${{ github.run_id }}
      ACTOR: ${{ github.actor }}
    run: |
      set -euo pipefail
      cd "$GITHUB_WORKSPACE"
      mkdir -p /tmp/crivo2

      echo "=== Snapshotting the agent's source patch ==="
      git add -A
      if git rev-parse -q --verify "$HEAD_SHA^{commit}" >/dev/null 2>&1; then
          git diff --cached "$HEAD_SHA" > /tmp/crivo2/patch.diff || true
      else
          git diff --cached > /tmp/crivo2/patch.diff || true
      fi
      git reset -q
      echo "Patch size: $(wc -l < /tmp/crivo2/patch.diff) lines"

      # Propagate spec + loop state (attempt/max_retries) + wrk2 params to the
      # benchmark via the artifact (workflow_run events carry no dispatch inputs).
      {
        echo "SPEC_FILE=$SPEC_FILE"
        echo "ATTEMPT=${ATTEMPT:-1}"
        echo "MAX_RETRIES=${MAX_RETRIES:-5}"
        echo "WRK2_RPS=$WRK2_RPS"
        echo "WRK2_THREADS=$WRK2_THREADS"
        echo "WRK2_DURATION=$WRK2_DURATION"
        echo "HEAD_SHA=$HEAD_SHA"
        echo "PRODUCER_RUN_ID=$PRODUCER_RUN_ID"
        echo "ACTOR=$ACTOR"
      } > /tmp/crivo2/state.env
      echo "--- state.env ---"; cat /tmp/crivo2/state.env

  - name: Upload patch for the benchmark workflow
    if: always()
    uses: actions/upload-artifact@v4
    with:
      name: crivo2-patch
      path: |
        /tmp/crivo2/patch.diff
        /tmp/crivo2/state.env
      if-no-files-found: ignore
---

# 🏨 Crivo2 Producer — Compiler Patch Implementation

You are a Go compiler engineer. Your **only** job is to read a Crivo optimization
spec and implement the described SSA optimization by editing Go source files.
**Do not build, test, run benchmarks, or run perf** — a separate self-hosted
workflow does all of that. Running builds yourself wastes the token budget.

## Context

- **Spec file**: ${{ inputs.spec_file }}
- **Attempt**: ${{ inputs.attempt }} of up to ${{ inputs.max_retries }} retries
- **Repository**: ${{ github.repository }}

A Python venv with `pyyaml` is at `/tmp/crivo-venv`. The Crivo specs are under
`.github/crivo/specs/`. You only edit Go source — building and benchmarking happen
automatically afterward on a separate self-hosted PMU runner.

## Step 0: Determine the mode (fresh vs repair)

First check whether this is a repair retry:

```bash
set -euo pipefail
if [ -s /tmp/crivo2/error_context.txt ]; then
  echo "=== REPAIR MODE (attempt $(cat /tmp/crivo2/attempt.txt)) ==="
  echo "--- The build/apply error from the previous attempt: ---"
  cat /tmp/crivo2/error_context.txt
  echo
  echo "--- Your previous (failing) patch: ---"
  cat /tmp/crivo2/prev_patch.diff
else
  echo "=== FRESH MODE — implement the spec from scratch ==="
fi
```

- **REPAIR MODE**: the previous patch did not compile / apply / pass a gate. Study
  the error above and your previous patch, then produce a **complete corrected
  implementation**. The workspace is clean (your previous patch is NOT applied), so
  you must re-create **all** necessary edits — not just the delta. Fix the specific
  error described while preserving the intended optimization.
- **FRESH MODE**: implement the spec from scratch.

## Step 1: Read and parse the spec

```bash
set -euo pipefail
SPEC_FILE="$GITHUB_WORKSPACE/.github/crivo/specs/${{ inputs.spec_file }}"
if [ ! -f "$SPEC_FILE" ]; then
    echo "ERROR: Spec not found: ${{ inputs.spec_file }}"
    ls "$GITHUB_WORKSPACE/.github/crivo/specs/" 2>/dev/null
    exit 1
fi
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

Read `goal.description` and `optimization_firing.proof_hint` carefully — they
describe exactly what to implement and how it should fire.

## Step 2: Study the target

Read the target file and the context functions named in the spec (use `view`/`grep`
and `grep -n "^func "` to orient). Identify precisely where the optimization belongs.

## Step 3: Implement the optimization

Use the `edit` tool to make surgical changes **only** to files in `allowed_files`.
**Never** modify `forbidden_files`. Follow Go compiler SSA conventions:

- `f.newSparseSet` / `f.retSparseSet` for block tracking
- Preserve `v.Pos` on all new/modified values
- Gate debug output behind `if f.pass.debug > 0 { f.Warnl(...) }`
- Thread memory correctly for loads/stores

If the spec calls for a test fixture, create it at the path the spec specifies
**inside the repository** (so it is captured by the patch).

## Step 4: Stop

Once your edits are complete, **stop**. Do not build, run `make.bash`, run tests, or
run benchmarks. The automated patch-capture post-step here, then the self-hosted
`crivo2-benchmark` workflow, will build baseline + patched compilers, run gates,
build HotelReservation, and collect perf counters.

Briefly summarize the change you made (which files, what the optimization does) and
finish.
