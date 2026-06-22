#!/usr/bin/env bash
# diff_harness.sh — differential compiler stress test for a Crivo2 patch.
#
# For every generated (or agent-authored) Go program, compile + run it with the
# BASELINE Go toolchain and with the PATCHED Go toolchain and compare the
# results. The patch is only ever blamed when the baseline behaves correctly,
# so an invalid program can never produce a false "break".
#
# A program counts as a BREAK when, with a healthy baseline, the patched
# toolchain:
#   - compile_hang : `go build` exceeds COMPILE_TIMEOUT (the exact gnostic-models
#                    failure mode we are guarding against), or
#   - compile_ice  : `go build` crashes / internal compiler error / non-zero exit
#                    while the baseline builds fine, or
#   - runtime_hang : the patched binary exceeds RUN_TIMEOUT while the baseline
#                    binary finished, or
#   - runtime_fail : the patched binary exits non-zero while the baseline exits 0, or
#   - miscompile   : both binaries run but print different output.
#
# On the first break the harness writes the repro + a machine-readable verdict
# and exits 0 (the *outcome* is reported in fuzz_status.json, not via exit code,
# so the workflow can always read it).
#
# Required env:
#   BASELINE_GO   path to baseline `go` binary
#   PATCHED_GO    path to patched  `go` binary
# Optional env:
#   CORPUS_DIR        dir of *.go programs to test         (default: /tmp/crivo2/fuzz/corpus)
#   OUT_DIR           where to write status + repro        (default: /tmp/crivo2)
#   COMPILE_TIMEOUT   seconds for a single `go build`      (default: 120)
#   RUN_TIMEOUT       seconds for a single program run     (default: 30)
#   MAX_PROGS         cap on programs tested (0 = all)     (default: 0)
set -u

CORPUS_DIR="${CORPUS_DIR:-/tmp/crivo2/fuzz/corpus}"
OUT_DIR="${OUT_DIR:-/tmp/crivo2}"
COMPILE_TIMEOUT="${COMPILE_TIMEOUT:-120}"
RUN_TIMEOUT="${RUN_TIMEOUT:-30}"
MAX_PROGS="${MAX_PROGS:-0}"

STATUS_JSON="${OUT_DIR}/fuzz_status.json"
REPRO_DIR="${OUT_DIR}/fuzz_repro"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$OUT_DIR" "$REPRO_DIR"

if [[ -z "${BASELINE_GO:-}" || -z "${PATCHED_GO:-}" ]]; then
  echo "diff_harness: BASELINE_GO and PATCHED_GO must be set" >&2
  exit 2
fi
if [[ ! -x "$BASELINE_GO" ]]; then echo "diff_harness: baseline go not executable: $BASELINE_GO" >&2; exit 2; fi
if [[ ! -x "$PATCHED_GO"  ]]; then echo "diff_harness: patched go not executable: $PATCHED_GO"  >&2; exit 2; fi

json_escape() { python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))'; }

write_status() {
  # args: broken kind file detail
  local broken="$1" kind="$2" file="$3" detail="$4"
  local file_j detail_j
  file_j="$(printf '%s' "$file" | json_escape)"
  detail_j="$(printf '%s' "$detail" | json_escape)"
  cat > "$STATUS_JSON" <<EOF
{
  "broken": ${broken},
  "kind": "${kind}",
  "file": ${file_j},
  "tested": ${TESTED},
  "baseline_go": "$($BASELINE_GO version 2>/dev/null | tr -d '"')",
  "patched_go": "$($PATCHED_GO version 2>/dev/null | tr -d '"')",
  "compile_timeout_s": ${COMPILE_TIMEOUT},
  "run_timeout_s": ${RUN_TIMEOUT},
  "detail": ${detail_j}
}
EOF
}

save_repro() {
  # args: file kind
  local f="$1" kind="$2"
  cp -f "$f" "${REPRO_DIR}/repro.go" 2>/dev/null || true
  echo "$kind" > "${REPRO_DIR}/kind.txt"
}

# Compile $1 (a .go file) with toolchain $2 into $3; honour COMPILE_TIMEOUT.
# Sets globals: BUILD_RC, BUILD_LOG
do_build() {
  local src="$1" go_bin="$2" out="$3"
  local pkgdir; pkgdir="$(dirname "$src")"
  BUILD_LOG="$WORK/build.log"
  GOFLAGS="" GOCACHE="$WORK/gocache" timeout "${COMPILE_TIMEOUT}" \
    "$go_bin" build -o "$out" "$src" >"$BUILD_LOG" 2>&1
  BUILD_RC=$?
}

# Run binary $1; honour RUN_TIMEOUT. Sets RUN_RC, RUN_OUT.
do_run() {
  local bin="$1"
  RUN_OUT="$(timeout "${RUN_TIMEOUT}" "$bin" 2>&1)"
  RUN_RC=$?
}

mapfile -t PROGS < <(ls "$CORPUS_DIR"/*.go 2>/dev/null | sort)
if [[ ${#PROGS[@]} -eq 0 ]]; then
  TESTED=0
  write_status "false" "no_corpus" "" "no .go programs found in ${CORPUS_DIR}"
  echo "diff_harness: no programs in $CORPUS_DIR" >&2
  cat "$STATUS_JSON"
  exit 0
fi

TESTED=0
for src in "${PROGS[@]}"; do
  if [[ "$MAX_PROGS" -gt 0 && "$TESTED" -ge "$MAX_PROGS" ]]; then break; fi
  TESTED=$((TESTED+1))

  base_bin="$WORK/base.bin"; rm -f "$base_bin"
  do_build "$src" "$BASELINE_GO" "$base_bin"; base_build_rc=$BUILD_RC
  # Baseline must compile; otherwise the program is invalid -> skip (not a break).
  if [[ $base_build_rc -ne 0 ]]; then
    continue
  fi
  do_run "$base_bin"; base_run_rc=$RUN_RC; base_out="$RUN_OUT"
  # Baseline must run cleanly; otherwise skip.
  if [[ $base_run_rc -ne 0 ]]; then
    continue
  fi

  # ---- patched toolchain ----
  patch_bin="$WORK/patch.bin"; rm -f "$patch_bin"
  do_build "$src" "$PATCHED_GO" "$patch_bin"; patch_build_rc=$BUILD_RC
  if [[ $patch_build_rc -eq 124 ]]; then
    save_repro "$src" "compile_hang"
    write_status "true" "compile_hang" "$src" "patched go build exceeded ${COMPILE_TIMEOUT}s while baseline built in time"
    echo "BREAK compile_hang: $src"; cat "$STATUS_JSON"; exit 0
  fi
  if [[ $patch_build_rc -ne 0 ]]; then
    save_repro "$src" "compile_ice"
    write_status "true" "compile_ice" "$src" "$(tail -c 4000 "$BUILD_LOG")"
    echo "BREAK compile_ice: $src"; cat "$STATUS_JSON"; exit 0
  fi

  do_run "$patch_bin"; patch_run_rc=$RUN_RC; patch_out="$RUN_OUT"
  if [[ $patch_run_rc -eq 124 ]]; then
    save_repro "$src" "runtime_hang"
    write_status "true" "runtime_hang" "$src" "patched binary exceeded ${RUN_TIMEOUT}s while baseline finished"
    echo "BREAK runtime_hang: $src"; cat "$STATUS_JSON"; exit 0
  fi
  if [[ $patch_run_rc -ne 0 ]]; then
    save_repro "$src" "runtime_fail"
    write_status "true" "runtime_fail" "$src" "patched exit=${patch_run_rc} baseline exit=0; out=$(printf '%s' "$patch_out" | tail -c 2000)"
    echo "BREAK runtime_fail: $src"; cat "$STATUS_JSON"; exit 0
  fi
  if [[ "$patch_out" != "$base_out" ]]; then
    save_repro "$src" "miscompile"
    { echo "=== baseline ==="; printf '%s\n' "$base_out";
      echo "=== patched ===";  printf '%s\n' "$patch_out"; } > "${REPRO_DIR}/diff.txt"
    write_status "true" "miscompile" "$src" "baseline=$(printf '%s' "$base_out" | tr '\n' ' ' | tail -c 500) patched=$(printf '%s' "$patch_out" | tr '\n' ' ' | tail -c 500)"
    echo "BREAK miscompile: $src"; cat "$STATUS_JSON"; exit 0
  fi
done

write_status "false" "none" "" "tested ${TESTED} programs, no divergence"
echo "diff_harness: OK, tested ${TESTED} programs, no break"
cat "$STATUS_JSON"
exit 0
