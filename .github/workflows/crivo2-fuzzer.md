---
name: Crivo2 Fuzzer
description: Compiler-stress agent of the Crivo2 pipeline. Runs on completion of the Crivo2 Producer, applies the producer's patch, builds baseline + patched Go compilers, then authors adversarial Go programs and (with a seeded random generator) differentially compiles+runs them on both toolchains to break the patched compiler BEFORE the expensive PMU benchmark sweep. Re-uploads the crivo2-patch artifact (passthrough) plus fuzz_status.json + repro so the benchmark can gate on it.
on:
  workflow_run:
    workflows: ["Crivo2 Producer"]
    types: [completed]
    branches: [main]
permissions:
  contents: read
  actions: read
engine: copilot
max-effective-tokens: 75000000
# The fuzzer only AUTHORS small Go programs and reasons about the patch — the
# deterministic generator + differential harness do the heavy compiling — so it runs
# on a GitHub-hosted runner. Building the two Go toolchains happens in pre-steps.
runs-on: ubuntu-latest
strict: false
timeout-minutes: 60
# Inert non-system safe output to suppress gh-aw's auto-injected create-issue — the
# fuzzer emits its verdict via fuzz_status.json inside the crivo2-patch artifact.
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
  - name: Checkout source at the producer's SHA
    uses: actions/checkout@v4
    with:
      ref: ${{ github.event.workflow_run.head_sha }}
      fetch-depth: 0
  - name: Download the producer's patch
    id: dl
    uses: actions/download-artifact@v4
    with:
      name: crivo2-patch
      path: /tmp/crivo2-patch
      run-id: ${{ github.event.workflow_run.id }}
      github-token: ${{ github.token }}
    continue-on-error: true
  - name: Apply patch, load state, build baseline + patched Go
    id: prep
    env:
      DL_OUTCOME: ${{ steps.dl.outcome }}
    run: |
      set -uo pipefail
      mkdir -p /tmp/crivo2 /tmp/crivo2/fuzz/corpus
      echo "skip" > /tmp/crivo2/fuzz_phase.txt

      # Propagate loop/spec state to the benchmark via the passthrough artifact.
      if [ -f /tmp/crivo2-patch/state.env ]; then
        cat /tmp/crivo2-patch/state.env >> "$GITHUB_ENV"
        echo "--- state.env ---"; cat /tmp/crivo2-patch/state.env
      fi

      # No patch / empty patch -> nothing to fuzz; let the benchmark report it.
      if [ "$DL_OUTCOME" != "success" ] || [ ! -s /tmp/crivo2-patch/patch.diff ]; then
        echo "No usable crivo2-patch — skipping fuzz, passing through."
        echo "no_patch" > /tmp/crivo2/fuzz_phase.txt
        echo "prep_ok=false" >> "$GITHUB_OUTPUT"
        exit 0
      fi
      cp /tmp/crivo2-patch/patch.diff /tmp/crivo2/patch.diff

      # Validate the patch applies cleanly against the producer SHA (in the
      # workspace) WITHOUT modifying the workspace — gh-aw injects its own
      # `Checkout repository` step AFTER these pre-steps, which would wipe any
      # in-workspace build. We therefore build both toolchains in /tmp from clean
      # clones and never depend on the workspace surviving.
      cd "$GITHUB_WORKSPACE"
      if ! git apply --check --whitespace=nowarn /tmp/crivo2/patch.diff 2> /tmp/crivo2/apply_err.txt; then
        echo "git apply failed — skipping fuzz, the benchmark will report the apply failure."
        cat /tmp/crivo2/apply_err.txt
        echo "apply" > /tmp/crivo2/fuzz_phase.txt
        echo "prep_ok=false" >> "$GITHUB_OUTPUT"
        exit 0
      fi
      echo "Patch applies cleanly."

      # Stash the fuzz tooling into /tmp so the post-step harness does not depend
      # on the (re-checked-out) workspace either.
      mkdir -p /tmp/crivo2/fuzz/scripts
      cp .github/crivo/fuzz/gen_random_go.py /tmp/crivo2/fuzz/scripts/
      cp .github/crivo/fuzz/diff_harness.sh  /tmp/crivo2/fuzz/scripts/
      chmod +x /tmp/crivo2/fuzz/scripts/diff_harness.sh

      # Bootstrap Go for make.bash (ubuntu-latest ships a usable Go).
      if ! command -v go >/dev/null 2>&1; then
        echo "No bootstrap Go on the runner."; echo "bootstrap" > /tmp/crivo2/fuzz_phase.txt
        echo "prep_ok=false" >> "$GITHUB_OUTPUT"; exit 0
      fi
      export GOROOT_BOOTSTRAP="$(go env GOROOT)"
      echo "Bootstrap Go: $(go version)  (GOROOT_BOOTSTRAP=$GOROOT_BOOTSTRAP)"

      echo "=== Building BASELINE Go (clean clone, no patch) ==="
      rm -rf /tmp/go2-baseline
      git clone -q "$GITHUB_WORKSPACE" /tmp/go2-baseline
      if ! ( cd /tmp/go2-baseline/src && GOROOT_BOOTSTRAP="$GOROOT_BOOTSTRAP" ./make.bash > /tmp/crivo2/baseline-make.log 2>&1 ); then
        echo "Baseline build failed (unexpected) — skipping fuzz."; tail -20 /tmp/crivo2/baseline-make.log
        echo "baseline_build" > /tmp/crivo2/fuzz_phase.txt
        echo "prep_ok=false" >> "$GITHUB_OUTPUT"; exit 0
      fi
      echo "Baseline: $(/tmp/go2-baseline/bin/go version)"

      echo "=== Building PATCHED Go (clean clone + patch) ==="
      rm -rf /tmp/go2-patched
      git clone -q "$GITHUB_WORKSPACE" /tmp/go2-patched
      if ! ( cd /tmp/go2-patched && git apply --whitespace=nowarn /tmp/crivo2/patch.diff ); then
        echo "git apply failed in the patched clone (unexpected after --check)."
        echo "apply" > /tmp/crivo2/fuzz_phase.txt
        echo "prep_ok=false" >> "$GITHUB_OUTPUT"; exit 0
      fi
      if ! ( cd /tmp/go2-patched/src && GOROOT_BOOTSTRAP="$GOROOT_BOOTSTRAP" ./make.bash > /tmp/crivo2/patched-make.log 2>&1 ); then
        echo "PATCHED build FAILED — the benchmark will report failed_phase=build."; tail -30 /tmp/crivo2/patched-make.log
        echo "patched_build" > /tmp/crivo2/fuzz_phase.txt
        echo "prep_ok=false" >> "$GITHUB_OUTPUT"; exit 0
      fi
      echo "Patched: $(/tmp/go2-patched/bin/go version)"

      # Pre-seed the corpus with random generated programs; the agent appends its
      # own adversarial cases into the same dir before the harness runs.
      python3 /tmp/crivo2/fuzz/scripts/gen_random_go.py \
        --out /tmp/crivo2/fuzz/corpus --count 300 --start-seed 1 || true

      echo "BASELINE_GO=/tmp/go2-baseline/bin/go" >> "$GITHUB_ENV"
      echo "PATCHED_GO=/tmp/go2-patched/bin/go"   >> "$GITHUB_ENV"
      echo "none" > /tmp/crivo2/fuzz_phase.txt
      echo "prep_ok=true" >> "$GITHUB_OUTPUT"
      echo "✅ Baseline + patched compilers ready; 300 random programs seeded."
post-steps:
  - name: Run differential fuzz harness
    if: always()
    env:
      PREP_OK: ${{ steps.prep.outputs.prep_ok }}
    run: |
      set -uo pipefail
      mkdir -p /tmp/crivo2
      if [ "${PREP_OK:-false}" != "true" ]; then
        PHASE="$(cat /tmp/crivo2/fuzz_phase.txt 2>/dev/null || echo skip)"
        echo "Prep did not complete (phase=$PHASE) — emitting non-break fuzz_status and passing through."
        python3 - "$PHASE" <<'PY'
      import json, sys
      json.dump({"broken": False, "kind": "skipped", "file": "",
                 "tested": 0, "detail": "fuzz skipped at phase: %s" % sys.argv[1]},
                open('/tmp/crivo2/fuzz_status.json', 'w'), indent=2)
      PY
        cat /tmp/crivo2/fuzz_status.json
        exit 0
      fi

      # Count what the agent + generator produced, then differentially test.
      echo "Corpus programs: $(ls /tmp/crivo2/fuzz/corpus/*.go 2>/dev/null | wc -l)"
      BASELINE_GO="${BASELINE_GO}" PATCHED_GO="${PATCHED_GO}" \
        CORPUS_DIR=/tmp/crivo2/fuzz/corpus OUT_DIR=/tmp/crivo2 \
        COMPILE_TIMEOUT=120 RUN_TIMEOUT=30 MAX_PROGS=0 \
        bash /tmp/crivo2/fuzz/scripts/diff_harness.sh || true

      if [ ! -s /tmp/crivo2/fuzz_status.json ]; then
        echo '{"broken": false, "kind": "harness_error", "file": "", "tested": 0, "detail": "harness produced no status"}' > /tmp/crivo2/fuzz_status.json
      fi
      echo "=== fuzz_status.json ==="; cat /tmp/crivo2/fuzz_status.json
  - name: Assemble crivo2-patch passthrough (+ fuzz verdict)
    if: always()
    run: |
      set -uo pipefail
      OUT=/tmp/crivo2-out
      mkdir -p "$OUT"
      # Pass the producer's patch + state through UNCHANGED so the benchmark applies
      # exactly what was fuzzed.
      cp /tmp/crivo2-patch/patch.diff "$OUT/patch.diff"   2>/dev/null || : > "$OUT/patch.diff"
      cp /tmp/crivo2-patch/state.env "$OUT/state.env"     2>/dev/null || true
      cp /tmp/crivo2/fuzz_status.json "$OUT/fuzz_status.json" 2>/dev/null || true
      if [ -d /tmp/crivo2/fuzz_repro ]; then
        mkdir -p "$OUT/fuzz_repro"
        cp -r /tmp/crivo2/fuzz_repro/* "$OUT/fuzz_repro/" 2>/dev/null || true
      fi
      echo "=== passthrough artifact contents ==="; find "$OUT" -type f | sed 's,^,  ,'
  - name: Upload crivo2-patch (passthrough for the benchmark)
    if: always()
    uses: actions/upload-artifact@v4
    with:
      name: crivo2-patch
      path: /tmp/crivo2-out/
      if-no-files-found: ignore
---

# 🧨 Crivo2 Fuzzer — Compiler Stress / Differential Test

You are a Go compiler test engineer. A **producer agent** just implemented an SSA
optimization (bounds-check elimination in `prove.go`) from a Crivo spec, and the
patch has **already been applied and built** for you:

- Baseline (unpatched) Go: `$BASELINE_GO`
- Patched Go: `$PATCHED_GO`

Your job: **try to break the patched compiler** with small, valid Go programs that
exercise the optimization, **before** the expensive PMU benchmark sweep runs. A real
prior patch passed every unit/correctness gate yet **hung the compiler** for 80+
minutes compiling slice/phi-heavy generated code — that is exactly the class of bug
you must catch here.

## What already happens automatically

A post-step runs a seeded random generator (`gen_random_go.py`, 300 programs) and a
differential harness (`diff_harness.sh`) that compiles+runs every program in
`/tmp/crivo2/fuzz/corpus/` with **both** toolchains under timeouts and flags a break
on: compile hang, compiler crash/ICE, patched-build failure, runtime hang/failure, or
**miscompilation** (baseline-vs-patched output divergence). Your hand-authored
programs are tested by that same harness — so just **write programs into the corpus
dir** and the harness does the rest.

## Your task

1. **Read the patch** to understand exactly what the optimization changed, so you can
   target it:
   ```bash
   sed -n '1,400p' /tmp/crivo2/patch.diff
   ```
   Look at which SSA facts / slice-len / slice-cap / Phi handling the patch added
   (e.g. `phiSliceLenLimit`, `SliceLen`/`SliceCap` of `Phi`). The break you want lives
   where the new reasoning is *unsound* or *non-terminating*.

2. **Author 15–30 adversarial Go programs** into `/tmp/crivo2/fuzz/corpus/` named
   `agent_NN.go`. Each program MUST:
   - be a self-contained `package main` with a `func main()` that prints a
     deterministic checksum with `fmt.Println` (fixed compile-time inputs only — no
     randomness, no time, no args), so any baseline-vs-patched output difference is a
     genuine **miscompile**;
   - be **panic-free and in-bounds by construction** under the baseline compiler (the
     harness ignores any program the baseline can't compile or run cleanly — those are
     not valid counterexamples);
   - stress the patched optimization: slices built through **non-dominating control
     flow** (if/else, switch, loops) so the value is a `Phi` of `SliceMake`s; mixed
     `len`/`cap` relationships; indexing and re-slicing right at `len`-derived bounds;
     deeply nested conditionals and loops that could make the prove pass iterate.
   Use the `edit` tool to create each file. Aim for diversity over volume.

3. **Optionally sanity-check** a couple of your programs compile under the baseline so
   you don't waste cases:
   ```bash
   "$BASELINE_GO" run /tmp/crivo2/fuzz/corpus/agent_01.go
   ```
   (Do NOT try to build huge real-world modules yourself — that burns the token
   budget; the harness handles all systematic testing.)

4. Write a one-paragraph summary to `/tmp/crivo2/fuzz_notes.md` describing the
   structures you targeted and why. (Informational only.)

## Important

- Do **not** edit the compiler source, the patch, or any workflow files.
- Do **not** run `make.bash` or rebuild the toolchains — they are already built.
- Keep each program small (tens of lines). Many small, structurally-diverse programs
  beat a few large ones.
- The post-step writes the final verdict to `fuzz_status.json`; you do not need to
  write it yourself.
