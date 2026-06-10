---
name: Crivo HotelReservation Research Pipeline
description: Research-driven pipeline that discovers compiler optimizations from academic literature, writes a Crivo spec, implements the optimization, builds DeathStarBench HotelReservation with both stock and patched compilers, runs under load with wrk2, and compares microarchitectural perf stat counters
on:
  workflow_dispatch:
    inputs:
      research_focus:
        description: "Research focus area (e.g., 'bounds check elimination', 'branch prediction', 'escape analysis', 'inlining', 'register allocation', or 'general')"
        required: false
        type: string
        default: "general"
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
  issues: read
engine: copilot
strict: true
timeout-minutes: 240
network:
  allowed:
    - defaults
    - github
    - go
    - python
    - "*"
tools:
  bash:
    - ":*"
  edit:
  fetch:
  github:
    toolsets:
      - repos
      - issues
safe-outputs:
  create-issue:
    title-prefix: "[crivo-hr-research] "
    max: 1
    labels:
      - crivo
      - hotelreservation
      - benchmark
      - performance
      - research
---

# 🔬 Crivo HotelReservation Research Pipeline

You are a performance-engineering researcher running the **complete Crivo research-to-optimization pipeline**. Your job has two major stages:

1. **Research Stage** — Discover promising compiler optimizations from academic literature (Google Scholar, ACM DL, arXiv, PLDI/CGO/CC proceedings), evaluate their applicability to the Go SSA compiler, and write a Crivo spec YAML for the most promising candidate.
2. **Implementation & Benchmarking Stage** — Execute the standard Crivo E2E pipeline: implement the optimization, validate it, build DeathStarBench HotelReservation with both stock and patched compilers, run under load with wrk2, and compare microarchitectural perf stat counters.

## Context

- **Research focus**: ${{ inputs.research_focus }}
- **Go branch**: ${{ inputs.go_branch }}
- **wrk2 RPS**: ${{ inputs.wrk2_rps }}
- **wrk2 threads**: ${{ inputs.wrk2_threads }}
- **wrk2 duration**: ${{ inputs.wrk2_duration }}s
- **Perf repeat**: ${{ inputs.perf_repeat }}
- **Repository**: ${{ github.repository }}

## Pipeline Overview

```
┌──────────────────────────────────────────────────────────────────────────┐
│              Crivo HotelReservation Research Pipeline                     │
├──────────────────────────────────────────────────────────────────────────┤
│                                                                          │
│  Phase 0: Research ──── Search academic papers, evaluate applicability   │
│       │                 to Go SSA, rank candidates, select best          │
│       │                                                                  │
│  Phase 1: Spec ─────── Write Crivo spec YAML for selected optimization  │
│       │                                                                  │
│  Phase 2: Bootstrap ─── Clone Crivo, Python venv, Go tools, wrk2, perf  │
│       │                                                                  │
│  Phase 3: Baseline ──── Build Go compiler, run SSA tests                │
│       │                                                                  │
│  Phase 4: Implement ─── Implement the optimization from the spec        │
│       │                                                                  │
│  Phase 5: Validate ──── 8-gate evidence chain (style, vet, race, etc.)  │
│       │                                                                  │
│  Phase 6: Build HR ──── Build HotelReservation with stock + patched Go  │
│       │                                                                  │
│  Phase 7: Perf Test ─── Deploy HR, run wrk2 load, collect perf stat     │
│       │                                                                  │
│  Phase 8: Report ────── Statistical comparison, issue with full data    │
│                                                                          │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## Phase 0: Academic Research — Discover Optimization Candidates

### 0a. Literature Search

Search for academic papers on compiler optimizations relevant to the Go SSA compiler.
Focus area: **${{ inputs.research_focus }}**

Use `fetch` to search Google Scholar and retrieve paper abstracts. Search for papers
that describe SSA-based compiler optimizations applicable to Go's compilation model.

**Search strategy:**

1. Search Google Scholar for papers on the focus area combined with SSA optimizations:
   - Query examples: `"SSA" "bounds check elimination" compiler optimization`,
     `"branch prediction" "compiler optimization" Go OR LLVM OR GCC`,
     `"escape analysis" "compiler" "static analysis"`, etc.
2. Also search for recent Go compiler issues that reference optimization opportunities:
   - GitHub issues in `golang/go` labeled `Performance` or `compiler/runtime`
3. Search arXiv for recent compiler optimization papers.

Execute the following searches. For each search, use `fetch` to retrieve the results page and extract paper titles, authors, years, and abstracts.

```bash
set -euo pipefail
echo "=== Phase 0a: Literature Search ==="
echo "Research focus: ${{ inputs.research_focus }}"

# Create research workspace
mkdir -p /tmp/crivo-research
cat > /tmp/crivo-research/search_queries.txt << 'EOF'
Go compiler SSA optimization opportunities
bounds check elimination SSA compiler
branch elimination conditional move SSA
escape analysis improvement Go compiler
dead code elimination SSA
loop invariant code motion SSA
strength reduction compiler optimization
register allocation graph coloring SSA
inlining heuristics compiler optimization
constant propagation sparse conditional SSA
value numbering global SSA optimization
alias analysis points-to compiler
devirtualization Go interface compiler
nil check elimination SSA
range analysis integer overflow compiler
EOF

echo "Search queries prepared. Will use web fetch for literature search."
```

Now perform the actual research. Use `fetch` to search Google Scholar for papers
related to the research focus. For each promising paper:

1. Note the title, authors, year, venue
2. Read the abstract
3. Evaluate applicability to Go's SSA compiler specifically
4. Consider implementation complexity (prefer optimizations that can be done in ≤300 lines)

**Evaluation criteria for selecting the best candidate:**

| Criterion | Weight | Description |
|-----------|--------|-------------|
| **Applicability** | 30% | Can this be implemented in Go's `cmd/compile/internal/ssa` package? |
| **Impact** | 25% | Will this measurably improve real workloads (especially microservices)? |
| **Novelty** | 15% | Is this NOT already implemented in the Go compiler? |
| **Complexity** | 20% | Can this be done in ≤300 lines, ≤3 files? |
| **Evidence** | 10% | Does the paper provide empirical evidence of improvement? |

### 0b. Evaluate Go Compiler Gaps

After the literature search, examine the current Go SSA compiler to identify which
optimizations from the literature are NOT yet implemented:

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"

echo "=== Phase 0b: Go SSA compiler analysis ==="

# List all SSA passes
echo "--- Current SSA passes ---"
grep -r 'name:' src/cmd/compile/internal/ssa/compile.go 2>/dev/null | head -40

# List all rewrite rules
echo "--- Rewrite rule files ---"
ls -la src/cmd/compile/internal/ssa/rewrite*.go 2>/dev/null | wc -l

# Check what optimizations exist
echo "--- Existing optimization passes ---"
grep -rn 'func.*pass.*func' src/cmd/compile/internal/ssa/compile.go 2>/dev/null | head -30

# Check prove.go capabilities
echo "--- prove.go functions ---"
grep -n '^func ' src/cmd/compile/internal/ssa/prove.go 2>/dev/null | head -20

# Check branchelim capabilities
echo "--- branchelim.go functions ---"
grep -n '^func ' src/cmd/compile/internal/ssa/branchelim.go 2>/dev/null | head -20

# Check existing optimizations in key files
echo "--- Key SSA optimization files ---"
for f in prove.go branchelim.go deadcode.go nilcheck.go loopbce.go phiopt.go fuse.go; do
    if [ -f "src/cmd/compile/internal/ssa/$f" ]; then
        lines=$(wc -l < "src/cmd/compile/internal/ssa/$f")
        echo "  $f: $lines lines"
    fi
done
```

### 0c. Existing Crivo Specs Check

Check which optimizations are already covered by existing Crivo specs to avoid duplication:

```bash
set -euo pipefail

echo "=== Phase 0c: Checking existing Crivo specs ==="

if [ ! -d /tmp/crivo ]; then
    git clone --depth 1 https://github.com/msr-central/crivo.git /tmp/crivo
fi

echo "--- Existing specs ---"
for spec in /tmp/crivo/agentic-workflows/specs/*.yaml; do
    if [ -f "$spec" ]; then
        name=$(grep '^name:' "$spec" | head -1)
        kind=$(grep '^kind:' "$spec" | head -1)
        echo "  $(basename $spec): $name | $kind"
    fi
done
```

### 0d. Select Best Candidate

Based on your research, select the single most promising optimization candidate.
Write a research summary with your ranking:

```bash
set -euo pipefail

echo "=== Phase 0d: Research Summary ==="
cat > /tmp/crivo-research/summary.md << 'SUMMARY_EOF'
# Compiler Optimization Research Summary

## Search Focus: ${{ inputs.research_focus }}

## Top Candidates (ranked)

### 1. [SELECTED] <Optimization Name>
- **Paper**: <title, authors, year, venue>
- **Key idea**: <one paragraph>
- **Go SSA applicability**: <how it maps to Go's SSA passes>
- **Target file(s)**: <e.g., prove.go, branchelim.go>
- **Estimated complexity**: <lines, files>
- **Expected impact**: <what perf counters should improve>
- **Not yet in Go because**: <why this gap exists>

### 2. <Runner-up>
- ...

### 3. <Third choice>
- ...

## Rationale for Selection
<Why candidate #1 is the best choice for implementation>
SUMMARY_EOF

cat /tmp/crivo-research/summary.md
```

**IMPORTANT**: Actually fill in the research summary with real findings from your
literature search. Do NOT use placeholder text. The summary must contain real paper
references and real analysis.

---

## Phase 1: Write the Crivo Spec

Based on the selected optimization, write a complete Crivo spec YAML file.
Use the existing specs as templates for format and structure.

```bash
set -euo pipefail

echo "=== Phase 1: Writing Crivo spec ==="

# The agent should create this file using the edit tool
# Template structure shown below for reference

cat > /tmp/crivo-research/spec_template.yaml << 'SPEC_EOF'
# This is a TEMPLATE — the agent must write the actual spec using edit tool
# based on the research findings from Phase 0

name: <kebab-case-name>
kind: <ssa_peephole|bounds_check_elimination|branch_elimination|...>

repo:
  path: ~/go
  branch: master

goal:
  description: >
    <Detailed description of the optimization, referencing the paper
    and explaining how it applies to Go's SSA compiler>
  target_file: src/cmd/compile/internal/ssa/<file>.go
  context_functions:
    - <function1>
    - <function2>

patch:
  generator: copilot_cli
  max_iterations: 3
  max_files_changed: 3
  max_lines_changed: 300

allowed_files:
  - src/cmd/compile/internal/ssa/**

forbidden_files:
  - src/runtime/**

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
    kind: <asm_absence|debug_output|...>
    command: <verification command>
    debug_command: <debug verification command>
    accept_partial_improvement: true
    forbidden_patterns:
      - <pattern to eliminate>
    fixture_path: /tmp/crivo/<fixture_file>.go
    fixture_prompt: >
      <Description of the Go test file to write that demonstrates
      the optimization opportunity>
    baseline_command: <baseline verification command>
    proof_hint: >
      <Detailed hint about how to verify the optimization fires,
      referencing the paper's key insight>

  differential:
    enabled: true

  benchmarks:
    enabled: false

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
SPEC_EOF

echo "Template written. Agent must now create the real spec based on research."
echo "Write the spec to: /tmp/crivo-research/generated_spec.yaml"
```

**CRITICAL**: Use the `edit` tool to create the actual spec file at
`/tmp/crivo-research/generated_spec.yaml`. Fill in ALL fields based on your
Phase 0 research. This spec will drive the entire rest of the pipeline.

After writing the spec, validate it:

```bash
set -euo pipefail
source /tmp/crivo-venv/bin/activate

echo "=== Validating generated spec ==="
python3 -c "
import yaml, json, sys

spec = yaml.safe_load(open('/tmp/crivo-research/generated_spec.yaml'))

required_fields = ['name', 'kind', 'goal', 'validation', 'allowed_files', 'forbidden_files', 'acceptance']
missing = [f for f in required_fields if f not in spec]
if missing:
    print(f'ERROR: Missing required fields: {missing}')
    sys.exit(1)

# Validate goal
goal = spec.get('goal', {})
if not goal.get('description'):
    print('ERROR: goal.description is empty')
    sys.exit(1)
if not goal.get('target_file'):
    print('ERROR: goal.target_file is empty')
    sys.exit(1)

# Validate optimization_firing
firing = spec.get('validation', {}).get('optimization_firing', {})
if not firing.get('fixture_prompt'):
    print('ERROR: optimization_firing.fixture_prompt is empty')
    sys.exit(1)

print('Spec validation passed!')
print(json.dumps({
    'name': spec['name'],
    'kind': spec['kind'],
    'target': goal.get('target_file', ''),
    'functions': goal.get('context_functions', []),
}, indent=2))
"
```

---

## Phase 2: Bootstrap Environment

Set up the complete toolchain. This includes cloning Crivo (specs + reports),
Python (for Crivo + reports), Go analysis tools, wrk2 (for load generation),
and Linux perf.

```bash
#!/bin/bash
set -euo pipefail
echo "🔧 Setting up Crivo HotelReservation environment..."

# 1. Python environment + Crivo
python3 -m venv /tmp/crivo-venv
source /tmp/crivo-venv/bin/activate
pip install --quiet pydantic click pyyaml tomli_w

# Clone and install Crivo from msr-central
if [ ! -d /tmp/crivo ]; then
  git clone --depth 1 https://github.com/msr-central/crivo.git /tmp/crivo
fi
pip install --quiet -e /tmp/crivo

# 2. Go analysis tools
echo "📦 Installing Go analysis tools..."
go install golang.org/x/tools/cmd/goimports@latest
go install honnef.co/go/tools/cmd/staticcheck@latest
go install golang.org/x/vuln/cmd/govulncheck@latest
go install github.com/securego/gosec/v2/cmd/gosec@latest
go install golang.org/x/perf/cmd/benchstat@latest

export PATH="$(go env GOPATH)/bin:$PATH"

# 3. wrk2 (load generator)
echo "📦 Installing wrk2..."
if ! command -v wrk2 &>/dev/null && ! command -v wrk &>/dev/null; then
    if [ -d /tmp/wrk2 ]; then rm -rf /tmp/wrk2; fi
    git clone --depth 1 https://github.com/giltene/wrk2.git /tmp/wrk2
    cd /tmp/wrk2 && make -j$(nproc) 2>&1 | tail -3
    cp /tmp/wrk2/wrk /usr/local/bin/wrk2 2>/dev/null || \
        cp /tmp/wrk2/wrk "$(go env GOPATH)/bin/wrk2"
    echo "✅ wrk2 installed"
fi

# 4. Verify Linux perf
if command -v perf &>/dev/null; then
    echo "✅ perf available: $(perf --version 2>&1 | head -1)"
else
    echo "⚠ perf not available -- will use fallback timing"
    echo "  To enable: apt-get install linux-tools-$(uname -r)"
fi

# 5. Docker (for MongoDB/memcached/Consul)
if command -v docker &>/dev/null; then
    echo "✅ Docker available: $(docker --version 2>&1 | head -1)"
else
    echo "⚠ Docker not available -- infrastructure services won't work"
fi

# 6. Verify everything
echo "=== Tool verification ==="
crivo --version 2>&1 | head -1 || echo "crivo: not installed (ok)"
goimports -h 2>&1 | head -1 || echo "goimports: missing"
staticcheck --version 2>&1 | head -1 || echo "staticcheck: missing"
wrk2 --version 2>&1 | head -1 || wrk --version 2>&1 | head -1 || echo "wrk2/wrk: missing"
echo "✅ Environment setup complete!"
```

**Important**: After the bootstrap, activate the venv in every subsequent bash call:
```bash
source /tmp/crivo-venv/bin/activate
export PATH="$(go env GOPATH)/bin:$PATH"
```

---

## Phase 3: Build Baseline Compiler

Build the Go compiler from source and establish the baseline.

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE/src"

echo "=== Phase 3: Building baseline compiler (~5 min) ==="
./make.bash 2>&1 | tail -20
echo "Baseline: $(../bin/go version)"
```

Run baseline SSA tests:

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE/src"

echo "=== Baseline SSA tests ==="
../bin/go test cmd/compile/internal/ssa -count=1 2>&1 | tail -20
echo "✅ Baseline tests passed"
```

Count optimization opportunities BEFORE implementing:

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"

echo "=== Counting optimization opportunities (baseline) ==="
src/../bin/go build -gcflags="-d=ssa/check_bce/debug=1" std 2>&1 | wc -l
```

If the count is **zero**, report as DEAD_CODE and stop.

---

## Phase 4: Implement the Optimization

Based on the generated spec from Phase 1, implement the optimization. Follow the spec's
`goal.description` and `optimization_firing.proof_hint` precisely.

### 4a. Study the Target

Read the target file and context functions identified in the spec:

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"

# Read the generated spec to get the target
python3 -c "
import yaml
spec = yaml.safe_load(open('/tmp/crivo-research/generated_spec.yaml'))
print(f'Target: {spec[\"goal\"][\"target_file\"]}')
print(f'Functions: {spec[\"goal\"].get(\"context_functions\", [])}')
print(f'Description: {spec[\"goal\"][\"description\"]}')
"
```

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"

# Read TARGET_FILE from the spec
TARGET_FILE=$(python3 -c "import yaml; print(yaml.safe_load(open('/tmp/crivo-research/generated_spec.yaml'))['goal']['target_file'])")
echo "=== Studying $TARGET_FILE ==="
wc -l "$TARGET_FILE"
grep -n "^func " "$TARGET_FILE" | head -30
```

### 4b. Implement

Use the `edit` tool to make surgical changes to the files listed in
`allowed_files`. Never modify files listed in `forbidden_files`.

Follow Go compiler SSA conventions:
- `f.newSparseSet` / `f.retSparseSet` for block tracking
- Preserve `v.Pos` on all new/modified values
- Gate debug output: `if f.pass.debug > 0 { f.Warnl(...) }`
- Thread memory correctly for loads/stores

### 4c. Rebuild and Verify

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE/src"

echo "=== Rebuilding with patch ==="
./make.bash 2>&1 | tail -20

echo "=== Verifying optimization fires ==="
../bin/go build -gcflags="-d=ssa/check_bce/debug=1" std 2>&1 | wc -l
echo "(compare with baseline - should show improvement)"
```

---

## Phase 5: Validation - 8-Gate Evidence Chain

Run every gate in order. **Stop and repair if any gate fails (max 3 attempts).**

### Gate 1: Style
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
export PATH="$(go env GOPATH)/bin:$PATH"
echo "=== Gate 1: Style ==="
goimports -l src/cmd/compile/internal/ssa/*.go 2>&1 | head -20
```

### Gate 2: Quality
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
echo "=== Gate 2: go vet ==="
src/../bin/go vet cmd/compile/internal/ssa 2>&1 | tail -10
```

### Gate 3: Security
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
export PATH="$(go env GOPATH)/bin:$PATH"
echo "=== Gate 3: Security ==="
govulncheck ./cmd/compile/... 2>&1 | tail -10 || echo "govulncheck done"
```

### Gate 4: Race Detection
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
echo "=== Gate 4: Race detector ==="
src/../bin/go test -race cmd/compile/internal/ssa -count=1 -timeout 300s 2>&1 | tail -20
```

### Gate 5: Patched Build
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE/src"
echo "=== Gate 5: Patched build ==="
./make.bash 2>&1 | tail -20
echo "✅ Build succeeded: $(../bin/go version)"
```

### Gate 6: Patched Tests
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
echo "=== Gate 6: Patched tests ==="
src/../bin/go test cmd/compile/internal/ssa -count=1 2>&1 | tail -20
```

### Gate 7: Optimization Firing
Verify the optimization fires using the spec's `optimization_firing` config:

```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
echo "=== Gate 7: Optimization firing ==="

# Generate the fixture from the spec's fixture_prompt
# (The agent should create the fixture file at the path specified in the spec)
# Then run the command from optimization_firing.command
```

### Gate 8: Differential (Optional)
```bash
set -euo pipefail
cd "$GITHUB_WORKSPACE"
echo "=== Gate 8: Differential ==="
# Compare patched vs baseline assembly for key functions
```

---

## Phase 6: Build DeathStarBench HotelReservation

Now build HotelReservation with BOTH the stock and patched Go compilers.

### 6a. Clone DeathStarBench

```bash
set -euo pipefail
echo "=== Phase 6a: Cloning DeathStarBench ==="

if [ ! -d /tmp/dsb ]; then
    git clone --depth 1 https://github.com/delimitrou/DeathStarBench.git /tmp/dsb
fi

echo "DeathStarBench version: $(cd /tmp/dsb && git rev-parse --short HEAD)"
ls /tmp/dsb/hotelReservation/cmd/
```

### 6b. Build All Microservices (Baseline - Stock Compiler)

```bash
set -euo pipefail
cd /tmp/dsb/hotelReservation

echo "=== Phase 6b: Building HotelReservation with STOCK compiler ==="

STOCK_GO=$(which go)
echo "Stock compiler: $($STOCK_GO version)"

mkdir -p /tmp/crivo-hr/baseline

SERVICES="frontend geo profile rate recommendation reservation search user"
for svc in $SERVICES; do
    echo "Building $svc (baseline)..."
    $STOCK_GO build -o "/tmp/crivo-hr/baseline/$svc" "./cmd/$svc/" 2>&1 | tail -3
    ls -lh "/tmp/crivo-hr/baseline/$svc" 2>/dev/null || echo "  FAILED"
done

echo "✅ Baseline build complete"
```

### 6c. Build All Microservices (Patched Compiler)

```bash
set -euo pipefail
cd /tmp/dsb/hotelReservation

echo "=== Phase 6c: Building HotelReservation with PATCHED compiler ==="

PATCHED_GO="$GITHUB_WORKSPACE/bin/go"
echo "Patched compiler: $($PATCHED_GO version)"

mkdir -p /tmp/crivo-hr/patched

SERVICES="frontend geo profile rate recommendation reservation search user"
for svc in $SERVICES; do
    echo "Building $svc (patched)..."
    GOROOT="$GITHUB_WORKSPACE" PATH="$GITHUB_WORKSPACE/bin:$PATH" \
        $PATCHED_GO build -o "/tmp/crivo-hr/patched/$svc" "./cmd/$svc/" 2>&1 | tail -3
    ls -lh "/tmp/crivo-hr/patched/$svc" 2>/dev/null || echo "  FAILED"
done

echo "✅ Patched build complete"
```

### 6d. Binary Size Comparison

```bash
set -euo pipefail
echo "=== Phase 6d: Binary size comparison ==="

python3 -c "
import os, json
services = 'frontend geo profile rate recommendation reservation search user'.split()
baseline = {s: os.path.getsize(f'/tmp/crivo-hr/baseline/{s}') for s in services if os.path.exists(f'/tmp/crivo-hr/baseline/{s}')}
patched = {s: os.path.getsize(f'/tmp/crivo-hr/patched/{s}') for s in services if os.path.exists(f'/tmp/crivo-hr/patched/{s}')}

print(f'{\"Service\":<20} {\"Baseline\":>12} {\"Patched\":>12} {\"Delta\":>10} {\"Δ%\":>8}')
print('-' * 64)
for svc in services:
    b, p = baseline.get(svc, 0), patched.get(svc, 0)
    d = p - b
    dp = (d / b * 100) if b > 0 else 0
    print(f'{svc:<20} {b:>12,} {p:>12,} {d:>+10,} {dp:>+7.2f}%')

json.dump({'baseline': baseline, 'patched': patched}, open('/tmp/crivo-hr/binary_sizes.json', 'w'), indent=2)
"
```

---

## Phase 7: Perf Stat Under Load (The Core Comparison)

This is the key phase. We deploy HotelReservation, drive load with wrk2 at
identical RPS, and collect `perf stat` hardware counters to compare the
microarchitectural impact of the compiler optimization.

### 7a. Start Infrastructure

```bash
set -euo pipefail
cd /tmp/dsb/hotelReservation

echo "=== Phase 7a: Starting infrastructure ==="

# Create infrastructure-only compose file
cat > /tmp/docker-compose-infra.yml <<'EOF'
version: "3.8"
services:
  consul:
    image: hashicorp/consul:latest
    ports:
      - "8500:8500"
    restart: unless-stopped
  jaeger:
    image: jaegertracing/all-in-one:latest
    ports:
      - "6831:6831/udp"
      - "16686:16686"
    restart: unless-stopped
  memcached-rate:
    image: memcached:latest
    ports: ["11214:11211"]
    restart: unless-stopped
  memcached-profile:
    image: memcached:latest
    ports: ["11213:11211"]
    restart: unless-stopped
  memcached-reserve:
    image: memcached:latest
    ports: ["11215:11211"]
    restart: unless-stopped
  mongodb-geo:
    image: mongo:5.0
    ports: ["27018:27017"]
    restart: unless-stopped
  mongodb-profile:
    image: mongo:5.0
    ports: ["27019:27017"]
    restart: unless-stopped
  mongodb-rate:
    image: mongo:5.0
    ports: ["27020:27017"]
    restart: unless-stopped
  mongodb-recommendation:
    image: mongo:5.0
    ports: ["27021:27017"]
    restart: unless-stopped
  mongodb-reservation:
    image: mongo:5.0
    ports: ["27022:27017"]
    restart: unless-stopped
  mongodb-user:
    image: mongo:5.0
    ports: ["27023:27017"]
    restart: unless-stopped
EOF

# Create local config
cat > /tmp/dsb/hotelReservation/config.json <<'EOF'
{
  "consulAddress": "localhost:8500",
  "jaegerAddress": "localhost:6831",
  "FrontendPort": "5000",
  "GeoPort": "8083",
  "GeoMongoAddress": "localhost:27018",
  "ProfilePort": "8081",
  "ProfileMongoAddress": "localhost:27019",
  "ProfileMemcAddress": "localhost:11213",
  "RatePort": "8084",
  "RateMongoAddress": "localhost:27020",
  "RateMemcAddress": "localhost:11214",
  "RecommendPort": "8085",
  "RecommendMongoAddress": "localhost:27021",
  "ReservePort": "8087",
  "ReserveMongoAddress": "localhost:27022",
  "ReserveMemcAddress": "localhost:11215",
  "SearchPort": "8082",
  "UserPort": "8086",
  "UserMongoAddress": "localhost:27023",
  "KnativeDomainName": ""
}
EOF

docker compose -f /tmp/docker-compose-infra.yml up -d 2>&1 | tail -5

echo "Waiting for infrastructure..."
sleep 15

# Verify Consul
for i in $(seq 1 30); do
    if curl -sf http://localhost:8500/v1/status/leader >/dev/null 2>&1; then
        echo "✅ Consul is ready"
        break
    fi
    sleep 2
done
```

### 7b. Run Baseline Under Load + Perf Stat

```bash
set -euo pipefail
cd /tmp/dsb/hotelReservation

echo "=== Phase 7b: Baseline perf stat under load ==="

SERVICES="geo profile rate recommendation reservation search user frontend"
WRK2_RPS="${{ inputs.wrk2_rps }}"
WRK2_THREADS="${{ inputs.wrk2_threads }}"
WRK2_DURATION="${{ inputs.wrk2_duration }}"
PERF_REPEAT="${{ inputs.perf_repeat }}"
PERF_EVENTS="cycles,instructions,L1-icache-load-misses,iTLB-load-misses,L1-dcache-loads,L1-dcache-load-misses,LLC-load-misses,branch-load-misses,branch-misses,r2424"
PERF_TMA="tma_backend_bound,tma_bad_speculation,tma_frontend_bound,tma_retiring"

# Start all baseline services
echo "Starting baseline microservices..."
for svc in $SERVICES; do
    /tmp/crivo-hr/baseline/$svc &
    echo $! > /tmp/crivo-hr-${svc}.pid
    echo "  Started $svc (PID $(cat /tmp/crivo-hr-${svc}.pid))"
done

echo "Warming up (15s)..."
sleep 15

# Verify frontend
for i in $(seq 1 10); do
    if curl -sf http://localhost:5000/ >/dev/null 2>&1; then
        echo "✅ Frontend responding"
        break
    fi
    sleep 2
done

FRONTEND_PID=$(cat /tmp/crivo-hr-frontend.pid 2>/dev/null || true)

mkdir -p /tmp/crivo-hr/baseline-perf

if command -v perf &>/dev/null && [ -n "$FRONTEND_PID" ]; then
    echo "Collecting perf stat (system-wide with TMA) under wrk2 load..."

    # System-wide perf stat with hardware counters + TMA top-level metrics
    sudo perf stat -a \
        -e "$PERF_EVENTS" \
        -M "$PERF_TMA" \
        -o /tmp/crivo-hr/baseline-perf/perf_stat.txt \
        -- sleep "$WRK2_DURATION" &
    PERF_PID=$!

    # Simultaneously drive load with wrk2 (-D exp for exponential distribution, -L for latency recording)
    WRK_CMD=$(command -v wrk2 2>/dev/null || command -v wrk 2>/dev/null || true)
    if [ -n "$WRK_CMD" ]; then
        echo "Running wrk2 -D exp -t${WRK2_THREADS} -c100 -d${WRK2_DURATION} -R${WRK2_RPS}..."
        LUA_PATH="/usr/share/lua/5.1/?.lua;/usr/share/lua/5.1/?/init.lua;;" \
        LUA_CPATH="/usr/lib/x86_64-linux-gnu/lua/5.1/?.so;;" \
        "$WRK_CMD" -D exp \
            -t"$WRK2_THREADS" -c100 -d"$WRK2_DURATION" \
            -L \
            -s /tmp/dsb/hotelReservation/wrk2/scripts/hotel-reservation/mixed-workload_type_1.lua \
            http://127.0.0.1:5000 \
            -R"$WRK2_RPS" \
            > /tmp/crivo-hr/baseline-perf/wrk2_output.txt 2>&1 || true
    else
        echo "wrk2 not available, using curl flood..."
        END=$(($(date +%s) + $WRK2_DURATION))
        while [ $(date +%s) -lt $END ]; do
            for j in $(seq 1 20); do
                curl -s "http://127.0.0.1:5000/hotels?inDate=2015-04-09&outDate=2015-04-10&lat=38.0235&lon=-122.095" >/dev/null &
            done
            sleep 1
        done
        wait
    fi

    wait $PERF_PID 2>/dev/null || true
    echo "✅ Baseline perf stat collected"
    cat /tmp/crivo-hr/baseline-perf/perf_stat.txt
else
    echo "⚠ perf or frontend not available -- falling back to compile-time perf"
fi

# Stop baseline services
echo "Stopping baseline services..."
for svc in $SERVICES; do
    PID=$(cat /tmp/crivo-hr-${svc}.pid 2>/dev/null || true)
    [ -n "$PID" ] && kill "$PID" 2>/dev/null || true
done
wait 2>/dev/null || true
echo "✅ Baseline services stopped"
```

### 7c. Run Patched Under Load + Perf Stat

```bash
set -euo pipefail
cd /tmp/dsb/hotelReservation

echo "=== Phase 7c: Patched perf stat under load ==="

SERVICES="geo profile rate recommendation reservation search user frontend"
WRK2_RPS="${{ inputs.wrk2_rps }}"
WRK2_THREADS="${{ inputs.wrk2_threads }}"
WRK2_DURATION="${{ inputs.wrk2_duration }}"
PERF_REPEAT="${{ inputs.perf_repeat }}"
PERF_EVENTS="cycles,instructions,L1-icache-load-misses,iTLB-load-misses,L1-dcache-loads,L1-dcache-load-misses,LLC-load-misses,branch-load-misses,branch-misses,r2424"
PERF_TMA="tma_backend_bound,tma_bad_speculation,tma_frontend_bound,tma_retiring"

# Start all patched services
echo "Starting patched microservices..."
for svc in $SERVICES; do
    /tmp/crivo-hr/patched/$svc &
    echo $! > /tmp/crivo-hr-${svc}.pid
    echo "  Started $svc (PID $(cat /tmp/crivo-hr-${svc}.pid))"
done

echo "Warming up (15s)..."
sleep 15

# Verify frontend
for i in $(seq 1 10); do
    if curl -sf http://localhost:5000/ >/dev/null 2>&1; then
        echo "✅ Frontend responding"
        break
    fi
    sleep 2
done

FRONTEND_PID=$(cat /tmp/crivo-hr-frontend.pid 2>/dev/null || true)

mkdir -p /tmp/crivo-hr/patched-perf

if command -v perf &>/dev/null && [ -n "$FRONTEND_PID" ]; then
    echo "Collecting perf stat (system-wide with TMA) under wrk2 load..."

    sudo perf stat -a \
        -e "$PERF_EVENTS" \
        -M "$PERF_TMA" \
        -o /tmp/crivo-hr/patched-perf/perf_stat.txt \
        -- sleep "$WRK2_DURATION" &
    PERF_PID=$!

    WRK_CMD=$(command -v wrk2 2>/dev/null || command -v wrk 2>/dev/null || true)
    if [ -n "$WRK_CMD" ]; then
        echo "Running wrk2 -D exp -t${WRK2_THREADS} -c100 -d${WRK2_DURATION} -R${WRK2_RPS}..."
        LUA_PATH="/usr/share/lua/5.1/?.lua;/usr/share/lua/5.1/?/init.lua;;" \
        LUA_CPATH="/usr/lib/x86_64-linux-gnu/lua/5.1/?.so;;" \
        "$WRK_CMD" -D exp \
            -t"$WRK2_THREADS" -c100 -d"$WRK2_DURATION" \
            -L \
            -s /tmp/dsb/hotelReservation/wrk2/scripts/hotel-reservation/mixed-workload_type_1.lua \
            http://127.0.0.1:5000 \
            -R"$WRK2_RPS" \
            > /tmp/crivo-hr/patched-perf/wrk2_output.txt 2>&1 || true
    else
        echo "wrk2 not available, using curl flood..."
        END=$(($(date +%s) + $WRK2_DURATION))
        while [ $(date +%s) -lt $END ]; do
            for j in $(seq 1 20); do
                curl -s "http://127.0.0.1:5000/hotels?inDate=2015-04-09&outDate=2015-04-10&lat=38.0235&lon=-122.095" >/dev/null &
            done
            sleep 1
        done
        wait
    fi

    wait $PERF_PID 2>/dev/null || true
    echo "✅ Patched perf stat collected"
    cat /tmp/crivo-hr/patched-perf/perf_stat.txt
else
    echo "⚠ perf or frontend not available -- falling back to compile-time perf"
fi

# Stop patched services
echo "Stopping patched services..."
for svc in $SERVICES; do
    PID=$(cat /tmp/crivo-hr-${svc}.pid 2>/dev/null || true)
    [ -n "$PID" ] && kill "$PID" 2>/dev/null || true
done
wait 2>/dev/null || true
echo "✅ Patched services stopped"
```

### 7d. Tear Down Infrastructure

```bash
set -euo pipefail
echo "=== Phase 7d: Tearing down infrastructure ==="
docker compose -f /tmp/docker-compose-infra.yml down 2>&1 | tail -3
echo "✅ Infrastructure stopped"
```

### 7e. Compilation Statistics

```bash
set -euo pipefail
cd /tmp/dsb/hotelReservation

echo "=== Phase 7e: Compilation statistics ==="

STOCK_GO=$(which go)
PATCHED_GO="$GITHUB_WORKSPACE/bin/go"

# Baseline stats
echo "--- Baseline escape analysis ---"
$STOCK_GO build -gcflags="-m=2" -o /dev/null ./cmd/... 2>&1 | grep -c "escapes to heap" || echo "0"

echo "--- Patched escape analysis ---"
GOROOT="$GITHUB_WORKSPACE" $PATCHED_GO build -gcflags="-m=2" -o /dev/null ./cmd/... 2>&1 | grep -c "escapes to heap" || echo "0"

echo "--- Baseline inlining ---"
$STOCK_GO build -gcflags="-m" -o /dev/null ./cmd/... 2>&1 | grep -c "can inline\|inlining call" || echo "0"

echo "--- Patched inlining ---"
GOROOT="$GITHUB_WORKSPACE" $PATCHED_GO build -gcflags="-m" -o /dev/null ./cmd/... 2>&1 | grep -c "can inline\|inlining call" || echo "0"

echo "--- Baseline BCE ---"
$STOCK_GO build -gcflags="-d=ssa/check_bce/debug=1" -o /dev/null ./cmd/... 2>&1 | wc -l

echo "--- Patched BCE ---"
GOROOT="$GITHUB_WORKSPACE" $PATCHED_GO build -gcflags="-d=ssa/check_bce/debug=1" -o /dev/null ./cmd/... 2>&1 | wc -l
```

---

## Phase 8: Generate Report and File Issue

### 8a. Generate Performance Report

```bash
source /tmp/crivo-venv/bin/activate

echo "=== Phase 8a: Generating performance report ==="

# Organize data for the report generator
mkdir -p /tmp/crivo-hr-report/baseline /tmp/crivo-hr-report/patched

# Copy perf data
cp /tmp/crivo-hr/baseline-perf/* /tmp/crivo-hr-report/baseline/ 2>/dev/null || true
cp /tmp/crivo-hr/patched-perf/* /tmp/crivo-hr-report/patched/ 2>/dev/null || true

# Copy binary sizes
cp /tmp/crivo-hr/binary_sizes.json /tmp/crivo-hr-report/ 2>/dev/null || true

# Generate the report
python3 /tmp/crivo/scripts/hotelreservation_perf_report.py /tmp/crivo-hr-report \
    --output /tmp/crivo-hr-report/report.md 2>&1

echo "=== Report ==="
cat /tmp/crivo-hr-report/report.md
```

### 8b. Create GitHub Issue

Create a detailed issue with the full perf comparison. The issue body should include:

**Title**: `[crivo-hr-research] <Optimization Name> — HotelReservation perf comparison (${{ inputs.wrk2_rps }} RPS)`

**Body**: Combine ALL the following sections:

```markdown
# 🔬🏨 Crivo HotelReservation Research Pipeline Report

**Research focus**: `${{ inputs.research_focus }}`
**Selected optimization**: <name from generated spec>
**Source paper**: <paper title, authors, year, venue>
**Go branch**: `${{ inputs.go_branch }}`
**wrk2 config**: ${{ inputs.wrk2_rps }} RPS, ${{ inputs.wrk2_threads }}T/100C, ${{ inputs.wrk2_duration }}s, -D exp
**Triggered by**: @${{ github.actor }}
**Run**: ${{ github.run_id }}

## Research Summary
<Include the full research summary from Phase 0d>
<List all papers considered, with links>
<Explain why the selected optimization was chosen>

## Generated Spec
<Include the full generated YAML spec>

## Summary
- **Optimization kind**: <from spec>
- **Target file**: <from spec>
- **Gates passed**: X/8

## Validation Gate Results
| Gate | Result | Notes |
|------|--------|-------|
| Style | ✅/❌ | ... |
| Quality | ✅/❌ | ... |
| Security | ✅/❌ | ... |
| Race | ✅/❌ | ... |
| Build | ✅/❌ | ... |
| Tests | ✅/❌ | ... |
| Firing | ✅/❌ | ... |
| Differential | ✅/❌ | ... |

## HotelReservation perf stat Comparison
<paste the full report.md content here>

## Compilation Statistics (HotelReservation)
<paste escape analysis / inlining / BCE deltas>

## wrk2 Latency Comparison
<paste wrk2 output for both variants>

## Patch Diff
<include the full git diff>

## Verdict
<APPROVED / MIXED / REJECTED / INCONCLUSIVE based on perf data>
```

### Verdict Criteria:

- **✅ APPROVED** — No significant perf regressions AND at least one significant improvement (cycles, cache misses, branch misses, or IPC)
- **⚠️ MIXED** — Some improvements but also some regressions in perf counters
- **❌ REJECTED** — Significant regressions in key counters (cycles, IPC, cache-miss-rate)
- **🔍 INCONCLUSIVE** — p-values too high, variance too large, or perf data unavailable

Include specific recommendations for next steps based on the verdict.
