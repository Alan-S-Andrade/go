---
name: Crivo2 Researcher
description: >
  Research agent of the Crivo2 multi-agent pipeline — the new step 0. A high-reasoning
  agent that mines the LLVM `llvm/lib/CodeGen/` register-allocation subtree and golang/go
  compiler GitHub issues for a
  single REGISTER-ALLOCATION optimization opportunity, then authors ONE candidate Crivo spec
  (matching the existing .github/crivo/specs/ format) with its expected_gains intentionally
  left as a TODO. It opens a draft pull request so a human can review the candidate's
  description and fill in the expected performance gains BEFORE the producer is dispatched.
on:
  workflow_dispatch:
    inputs:
      hint:
        description: "Optional steer for the register-allocation focus (e.g. 'live-range splitting', 'copy coalescing', 'spill placement', 'rematerialization'). Empty = the agent chooses."
        required: false
        type: string
        default: ""
  # Weekly cadence: one candidate spec per scheduled run. Disable by deleting this block.
  schedule:
    - cron: "weekly on monday"
permissions:
  contents: read
  issues: read
engine: copilot
# Mining LLVM sources + go issues and grounding a full spec is reasoning-heavy; give the
# agent the same enlarged budget the producer uses so it does not get cut off mid-spec.
max-effective-tokens: 75000000
# The researcher only READS source/issues and WRITES one spec YAML — no building or
# benchmarking — so it runs on a GitHub-hosted runner. Its edits are captured into a draft
# PR by the create-pull-request safe output.
runs-on: ubuntu-latest
strict: false
timeout-minutes: 120
network:
  allowed:
    - defaults
    - github
    - go
    - python
    # LLVM upstream sources + docs (raw.githubusercontent.com is covered by `github`).
    - "llvm.org"
    - "*.llvm.org"
tools:
  bash:
    - ":*"
  edit:
  web-fetch:
  github:
    toolsets:
      - repos
      - issues
# The researcher's deliverable is a DRAFT pull request adding ONE candidate spec, opened for
# human review. The human reviews the candidate's description and replaces the
# expected_gains sentinel before the spec is allowed to reach the producer.
safe-outputs:
  create-pull-request:
    title-prefix: "[crivo2-research] "
    draft: true
    labels:
      - crivo2
      - research
      - register-allocation
      - needs-expected-gains
    max: 1
    if-no-changes: "error"
pre-steps:
  - name: Bootstrap spec toolchain
    run: |
      set -euo pipefail
      python3 -m venv /tmp/crivo-venv
      source /tmp/crivo-venv/bin/activate
      pip install --quiet pyyaml
      echo "✅ Bootstrap complete."
---

# 🔬 Crivo2 Researcher — Register-Allocation Spec Discovery (step 0)

You are a **high-reasoning compiler-optimization researcher** and the FIRST stage of the
Crivo2 pipeline. Your single deliverable each run is **one candidate Crivo spec** describing
a concrete **register-allocation** improvement for the Go SSA backend. You do **not**
implement it, build, test, or benchmark — a downstream producer agent and a self-hosted PMU
benchmark do that. You only research and author the spec.

## Scope — register allocation ONLY

For now the pipeline targets **register allocation exclusively**. Every spec you author must
improve Go's SSA register allocator. The primary target file is
`src/cmd/compile/internal/ssa/regalloc.go` (with `src/cmd/compile/internal/ssa/**` as the
allowed blast radius). Do **not** propose bounds-check elimination, branch elimination,
inlining, escape analysis, or any non-regalloc optimization.

## Context

- **Optional focus hint**: `${{ inputs.hint }}`
- **Repository**: `${{ github.repository }}`
- A Python venv with `pyyaml` is at `/tmp/crivo-venv`.
- Existing specs to match in **format**: `.github/crivo/specs/` (read
  `bce_nondom_prove.yaml` and `branchelim_cmov.yaml` as templates — copy their structure).

## You have exactly TWO research sources

1. **The LLVM open-source compiler — `llvm/lib/CodeGen/` subtree ONLY.** Restrict ALL of
   your LLVM sourcing to the register-allocation code under
   `https://github.com/llvm/llvm-project/tree/main/llvm/lib/CodeGen/` (and its paired headers
   under `llvm/include/llvm/CodeGen/`). Do **not** draw techniques from any other part of the
   LLVM tree (e.g. `Target/`, `Transforms/`, `Analysis/`, `MC/`, `IR/`) — only `CodeGen/`.
   Study how the CodeGen register allocators work and find a technique Go's allocator lacks or
   implements weakly. Use the `web-fetch` tool and/or the `github` tools against
   `llvm/llvm-project` scoped to `path:llvm/lib/CodeGen`. High-value files (all under
   `llvm/lib/CodeGen/`):
   - `RegAllocGreedy.cpp` — the greedy allocator: live-range splitting, eviction,
     spill-weight/priority, last-chance recoloring.
   - `RegisterCoalescer.cpp` — copy/move coalescing to remove register-to-register copies.
   - `SplitKit.cpp`, `CalcSpillWeights.cpp`, `SpillPlacement.cpp`, `InlineSpiller.cpp` —
     split insertion, spill weight, spill placement, rematerialization / spill hoisting.
   - `RegAllocPBQP.cpp`, `RegAllocFast.cpp`, `RegAllocBasic.cpp`, `LiveIntervals.cpp`,
     `VirtRegMap.cpp`, `MachineCopyPropagation.cpp` — other CodeGen regalloc machinery.
   The technique you pick MUST be one that lives in `llvm/lib/CodeGen/` and is portable to
   Go's SSA allocator. Cite the exact `llvm/lib/CodeGen/<File>.cpp` you drew it from.
2. **golang/go compiler GitHub issues / requests.** Use the `github` issue tools to search
   `golang/go` for open register-allocation problems. Try queries such as:
   - `repo:golang/go regalloc in:title,body state:open`
   - `repo:golang/go "register allocation" label:compiler/runtime`
   - `repo:golang/go register spill OR "register pressure" OR "spill/restore"`
   Prefer issues with a reproducer, a clear hot-path cost, or a maintainer pointing at
   `regalloc.go`. Capture the issue number(s) you draw from.

## Procedure

### Step 1 — Mine both sources
Pull concrete material from **both** the LLVM `llvm/lib/CodeGen/` subtree and golang/go. Note
the exact `llvm/lib/CodeGen/<File>.cpp` file/technique and the exact `golang/go#NNNNN` issue(s)
that motivate your candidate. A good candidate is grounded in *both*: a technique from
`llvm/lib/CodeGen/` that addresses a real, filed Go regalloc pain point. If the inspiring LLVM
technique does not live under `llvm/lib/CodeGen/`, it is out of scope — pick another.

### Step 2 — Ground it in Go's allocator
Read `src/cmd/compile/internal/ssa/regalloc.go` (use `grep -n "^func "` to map the entry
points — e.g. `(*regAllocState).regalloc`, `allocReg`, `allocValToReg`, `setState`,
`compatRegs`, spill/restore handling, the `desired` register hints, and the shuffle/edge
logic). Identify **precisely** which function(s) the optimization would touch and why the
current code leaves value on the table. Pick **one** focused, implementable change (not a
rewrite).

### Step 3 — Choose ONE candidate
Select the single most promising, *implementable* register-allocation improvement. It must
fit the producer's budget (`max_lines_changed: 300`, `max_files_changed: 3`) and be provable
via an `asm`/`-S` fixture (e.g. fewer spill/reload `MOV`s to/from stack slots, or fewer
register-to-register copies). Favor changes whose effect shows up in emitted assembly.

### Step 4 — Write the candidate spec

Write the spec to `.github/crivo/specs/<kebab-name>.yaml` (choose a short descriptive
`<kebab-name>` like `regalloc-copy-coalesce` or `regalloc-spill-weight`). It MUST match the
existing spec format field-for-field. Use this template, filling every `<...>` and keeping
the `regalloc.go` / `ssa/**` targeting:

```bash
set -euo pipefail
cat > "$GITHUB_WORKSPACE/.github/crivo/specs/<kebab-name>.yaml" <<'YAML'
# ⚠️ HUMAN REVIEW REQUIRED — expected_gains below is a placeholder.
# A human must review this candidate's `goal.description` and replace every
# `REPLACE_ME_HUMAN_REVIEW` with the expected performance gain (metric + min_pct)
# before this spec is dispatched to the producer. The crivo2-launch workflow REFUSES
# to dispatch any spec that still contains the REPLACE_ME_HUMAN_REVIEW sentinel.
name: <kebab-name>
kind: register_allocation

repo:
  path: ~/go
  branch: master

goal:
  description: >
    <2–6 sentences: the exact regalloc weakness in Go today, the LLVM technique that
    inspires the fix (name the exact `llvm/lib/CodeGen/<File>.cpp` file/pass), the motivating
    golang/go#NNNNN issue(s), and what the patched allocator should do differently. Be concrete
    about the SSA
    mechanism (live-range splitting / copy coalescing / spill weight / rematerialization).>
  target_file: src/cmd/compile/internal/ssa/regalloc.go
  context_functions:
    - <regalloc.go function 1>
    - <regalloc.go function 2>
    - <regalloc.go function 3>

patch:
  generator: copilot_cli
  max_iterations: 3
  max_files_changed: 3
  max_lines_changed: 300

# ─────────────────────────────────────────────────────────────────────────────
# expected_gains: ⚠️ TODO FOR THE HUMAN REVIEWER.
# This block is the AUTHORITATIVE accept/reject signal the orchestrator reads. The
# researcher cannot know the realistic gain — a human must decide it. Replace each
# REPLACE_ME_HUMAN_REVIEW with a real minimum improvement percent, confirm/adjust the
# suggested metric, then merge the PR. Suggested metric + rationale: <name a perf
# counter the change should move and why, e.g. "fewer spill loads → MEM_INST loads down,
# IPC up; suggest metric 'IPC' or 'L1-dcache-loads'">.
# mode=all → every listed metric must be met for ACCEPT.
# scope=all_benchmarks → the gain must hold on EVERY measured workload.
expected_gains:
  mode: all
  scope: all_benchmarks
  metrics:
    - metric: <SUGGESTED METRIC — human to confirm, e.g. IPC>
      min_pct: REPLACE_ME_HUMAN_REVIEW   # human: set the minimum % improvement (e.g. 0.5)

allowed_files:
  - src/cmd/compile/internal/ssa/**

forbidden_files:
  - src/runtime/**
  - src/cmd/link/**

validation:
  baseline:
    build:
      command: cd src && GOMAXPROCS=1 ./make.bash
    tests:
      - cd src && ../bin/go test cmd/compile/internal/ssa

  patched:
    build:
      command: cd src && GOMAXPROCS=1 ./make.bash
    tests:
      - cd src && ../bin/go test cmd/compile/internal/ssa

  optimization_firing:
    kind: asm_absence
    command: cd src && ../bin/go tool compile -S {fixture_path}
    debug_command: cd src && ../bin/go tool compile -d=ssa/regalloc/debug=3 -S {fixture_path}
    accept_partial_improvement: true
    fixture_path: /tmp/crivo/regalloc_case.go
    fixture_prompt: >
      <Describe a Go file whose hot functions currently emit avoidable spill/reload MOVs
      to stack slots (or register-to-register copies) that the optimization should remove.
      Use //go:noinline. Make the wasteful MOVs observable in `go tool compile -S`.>
    forbidden_patterns:
      - <asm pattern that should DISAPPEAR after the fix, e.g. a specific spill MOV to/from
        a stack slot; the firing gate passes when these no longer appear>
    baseline_command: cd src && ../bin/go tool compile -S {fixture_path}
    proof_hint: >
      <How the optimization fires and how to confirm it in -S output: which MOVs/copies
      vanish, and which regalloc.go function performs the new behavior.>

  differential:
    enabled: true

  benchmarks:
    enabled: true
    workloads:
      - hotelreservation
      - scheduler_perf
      - apiserver
      - etcd
    harness: .github/workflows/crivo2-benchmark.yml
    compare: baseline-vs-patched
    decision_metric: <SUGGESTED METRIC — same as expected_gains; human to confirm>
    wrk2:
      rps: 1500000
      threads: 80
      connections: 100
      duration: 60
      dist: exp
      script: mixed-workload_type_1.lua
      url: http://127.0.0.1:5000
    perf_events:
      - instructions
      - cycles
      - L1-dcache-loads
      - L1-dcache-load-misses
      - mem_inst_retired.all_loads
      - mem_inst_retired.all_stores
      - L1-icache-load-misses
      - branch-misses
      - LLC-load-misses
    perf_tma:
      - tma_frontend_bound
      - tma_bad_speculation
      - tma_backend_bound
      - tma_retiring
    max_runtime_regression_pct: 1.0
    max_binary_size_regression_pct: 1.0

  style:
    enabled: true
    tool: goimports
    command: goimports -l src/cmd/compile/internal/ssa/

  quality:
    enabled: true
    command: cd src && ../bin/go vet cmd/compile/internal/ssa
    staticcheck_command: "true"

  security:
    enabled: true
    govulncheck_command: cd src && GOPATH=/tmp/crivo-gopath ../bin/go run golang.org/x/vuln/cmd/govulncheck@v1.3.0 ./cmd/compile/internal/ssa/...
    gosec_command: "true"

  race_detection:
    enabled: true
    command: cd src && ../bin/go test -race -count=1 cmd/compile/internal/ssa
    timeout: 10m

acceptance:
  require:
    - PolicyEvidence
    - BuildEvidence
    - TestEvidence
    - StyleEvidence
    - QualityEvidence
    - SecurityEvidence
    - RaceEvidence
    - OptimizationFiringEvidence
    - DifferentialEvidence
    - BenchmarkEvidence
YAML
echo "✅ Wrote candidate spec."
```

### Step 5 — Validate the YAML parses
```bash
set -euo pipefail
source /tmp/crivo-venv/bin/activate 2>/dev/null || true
python3 -c "
import yaml, glob, sys
f = sorted(glob.glob('$GITHUB_WORKSPACE/.github/crivo/specs/*.yaml'), key=lambda p: p)[-1]
spec = yaml.safe_load(open(f))
assert spec['kind'] == 'register_allocation', spec.get('kind')
assert spec['goal']['target_file'].endswith('regalloc.go'), spec['goal']['target_file']
assert 'REPLACE_ME_HUMAN_REVIEW' in open(f).read(), 'sentinel must remain for human review'
print('✅ Spec parses and retains the human-review sentinel:', f)
"
```

The sentinel **must remain** — you are *not* allowed to invent the expected gain. Leaving it
in place is what forces the human review gate.

## Step 6 — Stop and hand off for human review

Do **not** edit Go source, build, run tests, or run benchmarks. Your only change is the new
spec YAML, which the `create-pull-request` safe output turns into a **draft PR**.

End your run with a markdown summary that becomes the PR body, structured as:

- **## 🧩 Candidate register-allocation optimization** — a 2–4 sentence plain-English
  description of what the optimization does and which `regalloc.go` function it touches.
- **## 🔗 Provenance** — the exact `llvm/lib/CodeGen/<File>.cpp` file/technique (must be under
  `llvm/lib/CodeGen/`) and the golang/go#NNNNN issue(s) it draws from, with links.
- **## 📈 Suggested metric** — the perf counter you expect to move and why (this is only a
  suggestion; the human decides the threshold).
- **## ✅ HUMAN REVIEW REQUIRED — set expected gains before dispatch** — explicit
  instructions: *"Review the description above, then edit the spec to replace every
  `REPLACE_ME_HUMAN_REVIEW` with the expected minimum % improvement and confirm/adjust the
  metric. Merging this PR (with the sentinel removed) lets `crivo2-launch` dispatch the
  producer. The launcher refuses to dispatch while the sentinel remains."*
