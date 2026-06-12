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
# Build/perf/wrk2 require real hardware: a self-hosted runner with an accessible
# hardware PMU (for `sudo perf stat`) and enough cores to drive the wrk2 load.
# GitHub-hosted runners expose no PMU and too few cores, so perf/wrk2 yield no data.
runs-on: [self-hosted, linux, X64, crivo-pmu]
# The agent only edits source files; gh-aw requires the agent job to be
# read-only. All building, testing, gates, and benchmarking run as deterministic
# post-steps (NOT through the model). The perf report is written to the job
# summary and uploaded as an artifact; a companion workflow
# (crivo-hr-file-issue.yml) files the GitHub issue afterward with issues:write.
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
  - name: Bootstrap benchmarking toolchain
    run: |
      set -euo pipefail
      echo "🔧 Bootstrapping HotelReservation benchmarking toolchain..."

      # 1. Python environment (pyyaml is used by the agent to parse the spec).
      python3 -m venv /tmp/crivo-venv
      source /tmp/crivo-venv/bin/activate
      pip install --quiet pyyaml

      # 2. Go analysis tools
      echo "📦 Installing Go analysis tools..."
      go install golang.org/x/tools/cmd/goimports@latest
      go install honnef.co/go/tools/cmd/staticcheck@latest
      go install golang.org/x/vuln/cmd/govulncheck@latest
      go install github.com/securego/gosec/v2/cmd/gosec@latest
      go install golang.org/x/perf/cmd/benchstat@latest

      # 3. DeathStarBench (provides the workload services, the wrk2 Lua scripts,
      # and a vendored wrk2 patched with the `-D <dist>` option used below).
      echo "📦 Cloning DeathStarBench..."
      if [ ! -d /tmp/dsb ]; then
          git clone --depth 1 https://github.com/delimitrou/DeathStarBench.git /tmp/dsb
      fi

      # 4. wrk2 load generator — build DeathStarBench's vendored wrk2, NOT
      # giltene/wrk2 upstream. The mixed workload is driven with `-D exp`, an
      # option only the DeathStarBench fork supports; upstream wrk2 rejects `-D`
      # and silently prints its help text (yielding an empty load / no results).
      echo "📦 Building DeathStarBench wrk2..."
      if ! command -v wrk2 &>/dev/null; then
          git -C /tmp/dsb submodule update --init --depth 1 wrk2/deps/luajit
          ( cd /tmp/dsb/wrk2 && make -j"$(nproc)" > /tmp/wrk2-build.log 2>&1; tail -3 /tmp/wrk2-build.log )
          cp /tmp/dsb/wrk2/wrk /usr/local/bin/wrk2 2>/dev/null || cp /tmp/dsb/wrk2/wrk "$(go env GOPATH)/bin/wrk2"
      fi

      # 5. Capability checks
      command -v perf   &>/dev/null && echo "✅ perf: $(perf --version 2>&1 | head -1)"   || echo "⚠ perf not available"
      command -v docker &>/dev/null && echo "✅ docker: $(docker --version 2>&1 | head -1)" || echo "⚠ docker not available"
      echo "✅ Bootstrap complete."
# ---------------------------------------------------------------------------
# DETERMINISTIC MEASUREMENT (runs as plain shell AFTER the agent finishes its
# edit). The agent does NOT build, test, or benchmark — everything below is
# fully scripted: build both compilers, run validation gates, build the
# HotelReservation microservices, drive load with wrk2 while collecting
# perf stat counters, generate the report, and file the issue.
# ---------------------------------------------------------------------------
post-steps:
  - name: Build baseline + patched compilers
    id: build_compilers
    run: |
      set -euo pipefail
      export PATH="$(go env GOPATH)/bin:$PATH"

      echo "=== Snapshotting the agent's patch ==="
      cd "$GITHUB_WORKSPACE"
      mkdir -p /tmp/crivo-hr
      git add -A
      git diff --cached > /tmp/crivo-hr/patch.diff || true
      git reset -q
      echo "Patch size: $(wc -l < /tmp/crivo-hr/patch.diff) lines"

      # Baseline compiler from a clean clone (committed HEAD, EXCLUDES the
      # agent's uncommitted edits) -> guarantees an unpatched reference build.
      echo "=== Building BASELINE compiler (clean clone, ~5 min) ==="
      rm -rf /tmp/go-baseline
      git clone -q "$GITHUB_WORKSPACE" /tmp/go-baseline
      ( cd /tmp/go-baseline/src && ./make.bash > /tmp/crivo-hr/baseline-make.log 2>&1; tail -8 /tmp/crivo-hr/baseline-make.log )
      echo "Baseline: $(/tmp/go-baseline/bin/go version)"

      # Patched compiler from the workspace (HAS the agent's edits).
      echo "=== Building PATCHED compiler (~5 min) ==="
      if ( cd "$GITHUB_WORKSPACE/src" && ./make.bash > /tmp/crivo-hr/patched-make.log 2>&1 ); then
          tail -8 /tmp/crivo-hr/patched-make.log
          echo "Patched: $("$GITHUB_WORKSPACE/bin/go" version)"
          echo "patched_build=ok" >> "$GITHUB_OUTPUT"
      else
          echo "❌ PATCHED build FAILED -- the agent's edit does not compile."
          tail -40 /tmp/crivo-hr/patched-make.log
          echo "patched_build=failed" >> "$GITHUB_OUTPUT"
      fi

  - name: Validation gates (patched compiler)
    if: steps.build_compilers.outputs.patched_build == 'ok'
    run: |
      set -uo pipefail
      export PATH="$(go env GOPATH)/bin:$PATH"
      cd "$GITHUB_WORKSPACE"
      mkdir -p /tmp/crivo-hr
      GATES=/tmp/crivo-hr/gates.txt; : > "$GATES"

      echo "=== Gate 1: Style (goimports) ==="
      if [ -z "$(goimports -l src/cmd/compile/internal/ssa/*.go 2>&1 | head -20)" ]; then echo "style=PASS" | tee -a "$GATES"; else echo "style=FAIL" | tee -a "$GATES"; fi

      echo "=== Gate 2: go vet ==="
      if bin/go vet cmd/compile/internal/ssa > /tmp/crivo-hr/vet.log 2>&1; then echo "vet=PASS" | tee -a "$GATES"; else echo "vet=FAIL" | tee -a "$GATES"; tail -10 /tmp/crivo-hr/vet.log; fi

      echo "=== Gate 3: Security (govulncheck) ==="
      govulncheck ./cmd/compile/... > /tmp/crivo-hr/vuln.log 2>&1 && echo "security=PASS" | tee -a "$GATES" || echo "security=DONE" | tee -a "$GATES"

      echo "=== Gate 4: Race detector ==="
      if bin/go test -race cmd/compile/internal/ssa -count=1 -timeout 300s > /tmp/crivo-hr/race.log 2>&1; then echo "race=PASS" | tee -a "$GATES"; else echo "race=FAIL" | tee -a "$GATES"; tail -20 /tmp/crivo-hr/race.log; fi

      echo "=== Gate 5: SSA tests ==="
      if bin/go test cmd/compile/internal/ssa -count=1 > /tmp/crivo-hr/ssatest.log 2>&1; then echo "tests=PASS" | tee -a "$GATES"; else echo "tests=FAIL" | tee -a "$GATES"; tail -20 /tmp/crivo-hr/ssatest.log; fi

      echo "=== BCE opportunity counts (baseline vs patched) ==="
      BASE_BCE=$(/tmp/go-baseline/bin/go build -gcflags="-d=ssa/check_bce/debug=1" std 2>&1 | wc -l)
      PATCH_BCE=$(bin/go build -gcflags="-d=ssa/check_bce/debug=1" std 2>&1 | wc -l)
      echo "bce_baseline=$BASE_BCE" | tee -a "$GATES"
      echo "bce_patched=$PATCH_BCE" | tee -a "$GATES"

  - name: Build HotelReservation (baseline + patched)
    if: steps.build_compilers.outputs.patched_build == 'ok'
    run: |
      set -euo pipefail
      cd /tmp/dsb/hotelReservation
      SERVICES="frontend geo profile rate recommendation reservation search user"
      mkdir -p /tmp/crivo-hr/baseline /tmp/crivo-hr/patched

      echo "=== Building HotelReservation with BASELINE compiler ==="
      BASELINE_GO=/tmp/go-baseline/bin/go
      for svc in $SERVICES; do
          GOROOT=/tmp/go-baseline PATH="/tmp/go-baseline/bin:$PATH" \
            $BASELINE_GO build -o "/tmp/crivo-hr/baseline/$svc" "./cmd/$svc/" 2>&1 | tail -3
          ls -lh "/tmp/crivo-hr/baseline/$svc" 2>/dev/null || echo "  $svc FAILED"
      done

      echo "=== Building HotelReservation with PATCHED compiler ==="
      PATCHED_GO="$GITHUB_WORKSPACE/bin/go"
      for svc in $SERVICES; do
          GOROOT="$GITHUB_WORKSPACE" PATH="$GITHUB_WORKSPACE/bin:$PATH" \
            $PATCHED_GO build -o "/tmp/crivo-hr/patched/$svc" "./cmd/$svc/" 2>&1 | tail -3
          ls -lh "/tmp/crivo-hr/patched/$svc" 2>/dev/null || echo "  $svc FAILED"
      done

      python3 -c "
      import os, json
      services = 'frontend geo profile rate recommendation reservation search user'.split()
      base = {s: os.path.getsize(f'/tmp/crivo-hr/baseline/{s}') for s in services if os.path.exists(f'/tmp/crivo-hr/baseline/{s}')}
      patch = {s: os.path.getsize(f'/tmp/crivo-hr/patched/{s}') for s in services if os.path.exists(f'/tmp/crivo-hr/patched/{s}')}
      json.dump({'baseline': base, 'patched': patch}, open('/tmp/crivo-hr/binary_sizes.json','w'), indent=2)
      print(f'{\"Service\":<16}{\"Baseline\":>12}{\"Patched\":>12}{\"Delta\":>10}')
      for s in services:
          b, p = base.get(s,0), patch.get(s,0)
          print(f'{s:<16}{b:>12,}{p:>12,}{p-b:>+10,}')
      "

  - name: Perf stat under wrk2 load (baseline + patched)
    if: steps.build_compilers.outputs.patched_build == 'ok'
    env:
      WRK2_RPS: ${{ inputs.wrk2_rps }}
      WRK2_THREADS: ${{ inputs.wrk2_threads }}
      WRK2_DURATION: ${{ inputs.wrk2_duration }}
    run: |
      set -uo pipefail
      cd /tmp/dsb/hotelReservation

      PERF_EVENTS="cycles,instructions,L1-icache-load-misses,iTLB-load-misses,L1-dcache-loads,L1-dcache-load-misses,LLC-load-misses,branch-load-misses,branch-misses,r2424"
      PERF_TMA="tma_backend_bound,tma_bad_speculation,tma_frontend_bound,tma_retiring"
      SERVICES="geo profile rate recommendation reservation search user frontend"

      cat > /tmp/docker-compose-infra.yml <<'EOF'
      version: "3.8"
      services:
        consul:
          image: hashicorp/consul:latest
          ports: ["8500:8500"]
          restart: unless-stopped
        jaeger:
          image: jaegertracing/all-in-one:latest
          ports: ["6831:6831/udp", "16686:16686"]
          restart: unless-stopped
        memcached-rate:    { image: memcached:latest, ports: ["11214:11211"], restart: unless-stopped }
        memcached-profile: { image: memcached:latest, ports: ["11213:11211"], restart: unless-stopped }
        memcached-reserve: { image: memcached:latest, ports: ["11215:11211"], restart: unless-stopped }
        mongodb-geo:            { image: "mongo:5.0", ports: ["27018:27017"], restart: unless-stopped }
        mongodb-profile:        { image: "mongo:5.0", ports: ["27019:27017"], restart: unless-stopped }
        mongodb-rate:           { image: "mongo:5.0", ports: ["27020:27017"], restart: unless-stopped }
        mongodb-recommendation: { image: "mongo:5.0", ports: ["27021:27017"], restart: unless-stopped }
        mongodb-reservation:    { image: "mongo:5.0", ports: ["27022:27017"], restart: unless-stopped }
        mongodb-user:           { image: "mongo:5.0", ports: ["27023:27017"], restart: unless-stopped }
      EOF

      cat > /tmp/dsb/hotelReservation/config.json <<'EOF'
      {
        "consulAddress": "localhost:8500",
        "jaegerAddress": "localhost:6831",
        "FrontendPort": "5000",
        "GeoPort": "8083", "GeoMongoAddress": "localhost:27018",
        "ProfilePort": "8081", "ProfileMongoAddress": "localhost:27019", "ProfileMemcAddress": "localhost:11213",
        "RatePort": "8084", "RateMongoAddress": "localhost:27020", "RateMemcAddress": "localhost:11214",
        "RecommendPort": "8085", "RecommendMongoAddress": "localhost:27021",
        "ReservePort": "8087", "ReserveMongoAddress": "localhost:27022", "ReserveMemcAddress": "localhost:11215",
        "SearchPort": "8082",
        "UserPort": "8086", "UserMongoAddress": "localhost:27023",
        "KnativeDomainName": ""
      }
      EOF

      docker compose -f /tmp/docker-compose-infra.yml up -d 2>&1 | tail -5
      echo "Waiting for infrastructure..."; sleep 15
      for i in $(seq 1 30); do curl -sf http://localhost:8500/v1/status/leader >/dev/null 2>&1 && { echo "✅ Consul ready"; break; }; sleep 2; done

      run_variant () {
          local variant="$1" outdir="/tmp/crivo-hr/${1}-perf"
          mkdir -p "$outdir"
          echo "=== Perf stat under load: $variant ==="
          for svc in $SERVICES; do /tmp/crivo-hr/$variant/$svc & echo $! > /tmp/crivo-hr-${svc}.pid; done
          echo "Warming up (15s)..."; sleep 15
          for i in $(seq 1 10); do curl -sf http://localhost:5000/ >/dev/null 2>&1 && { echo "✅ frontend up"; break; }; sleep 2; done

          if command -v perf &>/dev/null; then
              sudo perf stat -a -e "$PERF_EVENTS" -M "$PERF_TMA" -o "$outdir/perf_stat.txt" -- sleep "$WRK2_DURATION" &
              local perf_pid=$!
              local wrk_cmd; wrk_cmd=$(command -v wrk2 2>/dev/null || command -v wrk 2>/dev/null || true)
              if [ -n "$wrk_cmd" ]; then
                  LUA_PATH="/usr/share/lua/5.1/?.lua;/usr/share/lua/5.1/?/init.lua;;" \
                  LUA_CPATH="/usr/lib/x86_64-linux-gnu/lua/5.1/?.so;;" \
                  "$wrk_cmd" -D exp -t"$WRK2_THREADS" -c100 -d"$WRK2_DURATION" -L \
                      -s /tmp/dsb/hotelReservation/wrk2/scripts/hotel-reservation/mixed-workload_type_1.lua \
                      http://127.0.0.1:5000 -R"$WRK2_RPS" > "$outdir/wrk2_output.txt" 2>&1 || true
              fi
              wait $perf_pid 2>/dev/null || true
              echo "--- $variant perf_stat ---"; cat "$outdir/perf_stat.txt" 2>/dev/null || true
          else
              echo "⚠ perf unavailable"
          fi

          for svc in $SERVICES; do local p; p=$(cat /tmp/crivo-hr-${svc}.pid 2>/dev/null || true); [ -n "$p" ] && kill "$p" 2>/dev/null || true; done
          wait 2>/dev/null || true
      }

      run_variant baseline
      run_variant patched

      docker compose -f /tmp/docker-compose-infra.yml down 2>&1 | tail -3 || true
      echo "✅ Benchmarking complete."

  - name: Generate perf report (job summary + artifact)
    if: always()
    env:
      SPEC_FILE: ${{ inputs.spec_file }}
      GO_BRANCH: ${{ inputs.go_branch }}
      WRK2_RPS: ${{ inputs.wrk2_rps }}
      WRK2_THREADS: ${{ inputs.wrk2_threads }}
      WRK2_DURATION: ${{ inputs.wrk2_duration }}
      ACTOR: ${{ github.actor }}
      RUN_ID: ${{ github.run_id }}
      BUILD_STATUS: ${{ steps.build_compilers.outputs.patched_build }}
    run: |
      set -uo pipefail
      source /tmp/crivo-venv/bin/activate 2>/dev/null || true
      SPEC_NAME="${SPEC_FILE%.yaml}"

      mkdir -p /tmp/crivo-hr-report/baseline /tmp/crivo-hr-report/patched
      cp /tmp/crivo-hr/baseline-perf/* /tmp/crivo-hr-report/baseline/ 2>/dev/null || true
      cp /tmp/crivo-hr/patched-perf/*  /tmp/crivo-hr-report/patched/  2>/dev/null || true
      cp /tmp/crivo-hr/binary_sizes.json /tmp/crivo-hr-report/ 2>/dev/null || true

      REPORT=/tmp/crivo-hr-report/report.md
      python3 "$GITHUB_WORKSPACE/.github/crivo/scripts/hotelreservation_perf_report.py" /tmp/crivo-hr-report --output "$REPORT" 2>/dev/null || true

      # Assemble the issue body (consumed by the companion crivo-hr-file-issue workflow).
      BODY=/tmp/crivo-hr-report/issue_body.md
      {
        echo "# 🏨 Crivo HotelReservation Performance Report"
        echo
        echo "- **Spec**: \`$SPEC_FILE\`"
        echo "- **Go branch**: \`$GO_BRANCH\`"
        echo "- **wrk2 config**: $WRK2_RPS RPS, ${WRK2_THREADS}T/100C, ${WRK2_DURATION}s, -D exp"
        echo "- **Triggered by**: @$ACTOR"
        echo "- **Run**: $RUN_ID"
        echo "- **Patched compiler build**: ${BUILD_STATUS:-unknown}"
        echo
        echo "## Validation Gates"
        echo '```'; cat /tmp/crivo-hr/gates.txt 2>/dev/null || echo "(no gate results — patched build failed)"; echo '```'
        echo
        echo "## perf stat — baseline"
        echo '```'; cat /tmp/crivo-hr/baseline-perf/perf_stat.txt 2>/dev/null || echo "(none)"; echo '```'
        echo "## perf stat — patched"
        echo '```'; cat /tmp/crivo-hr/patched-perf/perf_stat.txt 2>/dev/null || echo "(none)"; echo '```'
        if [ -f "$REPORT" ]; then echo; echo "## Generated Report"; echo; cat "$REPORT"; fi
        echo
        echo "## Patch Diff"
        echo '```diff'; head -400 /tmp/crivo-hr/patch.diff 2>/dev/null || echo "(empty)"; echo '```'
      } > "$BODY"

      echo "[crivo-hr] ${SPEC_NAME} — HotelReservation perf comparison (${WRK2_RPS} RPS)" > /tmp/crivo-hr-report/issue_title.txt

      # Surface the full report in the run's job summary.
      cat "$BODY" >> "$GITHUB_STEP_SUMMARY" 2>/dev/null || true

  - name: Upload results
    if: always()
    uses: actions/upload-artifact@v4
    with:
      name: crivo-hr-results
      path: |
        /tmp/crivo-hr/patch.diff
        /tmp/crivo-hr/gates.txt
        /tmp/crivo-hr/binary_sizes.json
        /tmp/crivo-hr/baseline-perf/
        /tmp/crivo-hr/patched-perf/
        /tmp/crivo-hr-report/report.md
        /tmp/crivo-hr-report/issue_title.txt
        /tmp/crivo-hr-report/issue_body.md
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

The toolchain, wrk2, and DeathStarBench (at `/tmp/dsb`) have already been
installed for you by a setup step. The Crivo specs are vendored into this
repository under `.github/crivo/specs/`.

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
run tests, or run benchmarks. A scripted post-step will automatically:

1. Build the baseline (unpatched) and patched compilers
2. Run all validation gates (style, vet, govulncheck, race, SSA tests, BCE counts)
3. Build the HotelReservation microservices with both compilers
4. Drive load with wrk2 while collecting `perf stat` hardware counters
5. Generate the comparison report and file a GitHub issue with the results

Briefly summarize the change you made (which files, what the optimization does)
and finish.
