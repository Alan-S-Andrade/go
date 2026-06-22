#!/usr/bin/env python3
"""
asm_instruction_delta.py — disassemble baseline vs patched benchmark binaries and
report how many of an optimization's *targeted* machine instructions were actually
removed, versus the expected/ideal reduction the spec declares.

Why this exists
---------------
The opt pipeline measures an optimization's *effect* with PMU counters
(L1i MPKI, IPC, …). This script measures its *mechanism*: it disassembles the
real application/benchmark binaries built with the baseline and the patched Go
compiler and counts the instruction classes the optimization is supposed to
eliminate (e.g. ``IDIVQ``/``DIVL`` for div-elim, ``JLE``/``JGE`` for branchelim,
``runtime.panicBounds`` calls for bounds-check elimination). It then reports, per
targeted instruction class:

    baseline_count   occurrences with the clean compiler
    patched_count    occurrences with the patched compiler
    actual_removed   baseline_count - patched_count           (the "seen" reduction)
    expected_removed the spec's declared ideal reduction       (the "ideal")
    delta            actual_removed - expected_removed         (<0 = shortfall)
    achievement_pct  100 * actual_removed / expected_removed

Disassembler
------------
Uses ``go tool objdump`` (the Go toolchain's own disassembler): it is symbol-aware,
needs no extra dependency, works on every GOARCH, and — crucially — emits the SAME
Plan9/Go mnemonics (``IDIVQ``, ``JLE``, ``CMOVQ``) the specs already use in
``optimization_firing.forbidden_patterns``, so the targeted-instruction patterns
match 1:1 with no Intel/AT&T translation layer. (Intel XED also decodes Go amd64
binaries and can be used as an independent cross-check, but its iclass vocabulary
— ``IDIV``/``DIV``/``JLE`` without Go width suffixes — would need a mapping table.)

Targeted instructions
---------------------
Taken from the spec's ``optimization_firing.forbidden_patterns`` (the instructions
the optimization is meant to make absent), unless overridden with ``--pattern``.

Expected / ideal reduction
--------------------------
Per pattern, ``expected_removed`` is resolved in this order:
  1. ``optimization_firing.expected_reductions`` in the spec, an optional list of
     ``{pattern: NAME, count: N}`` or ``{pattern: NAME, pct: P}`` entries
     (``pct`` is a percentage of the aggregate baseline count).
  2. Otherwise the default *ideal = full elimination*: ``expected_removed`` equals
     the aggregate baseline count (i.e. ideally none of the targeted instructions
     remain). The report flags rows that fell back to this default so an aspirational
     whole-binary target is never mistaken for a spec-declared one.

Pattern matching
----------------
Each pattern is matched as a whole token on every disassembled instruction line:
a mnemonic like ``JL`` will not match ``JLE``/``JMP``, and a call target like
``runtime.panicIndex`` matches ``CALL runtime.panicIndex(SB)`` but not a longer
symbol. One match == one instruction (objdump prints one instruction per line).

Usage
-----
    asm_instruction_delta.py \
        --go /path/to/bin/go \
        --spec .github/opt/specs/div_elim_prove.yaml \
        --binary frontend=/tmp/opt/baseline/frontend:/tmp/opt/patched/frontend \
        --binary geo=/tmp/opt/baseline/geo:/tmp/opt/patched/geo \
        --json /tmp/opt/asm_delta.json \
        --output /tmp/opt/asm_delta.md

Exit code is always 0 (reporting tool) unless ``--require`` is given, in which case
it exits 2 when any pattern's ``actual_removed`` is negative (a targeted instruction
class GREW under the patch — the optimization made things worse). Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys


def _load_spec_patterns(spec_path: str) -> tuple[list[str], dict[str, dict]]:
    """Return (forbidden_patterns, {pattern: {'count'|'pct': value}}) from a spec.

    Missing file / fields degrade to ([], {}). Parsed with PyYAML if available,
    else a tiny line scanner for the two blocks we need (keeps the script
    dependency-free on runners without pyyaml)."""
    try:
        import yaml  # type: ignore
        with open(spec_path) as fh:
            doc = yaml.safe_load(fh) or {}
        of = ((doc.get("validation") or {}).get("optimization_firing")
              or doc.get("optimization_firing") or {})
        patterns = [str(p) for p in (of.get("forbidden_patterns") or [])]
        expected: dict[str, dict] = {}
        for e in (of.get("expected_reductions") or []):
            if not isinstance(e, dict):
                continue
            name = e.get("pattern")
            if name is None:
                continue
            if "count" in e:
                expected[str(name)] = {"count": float(e["count"])}
            elif "pct" in e:
                expected[str(name)] = {"pct": float(e["pct"])}
        return patterns, expected
    except Exception:
        return _scan_spec_patterns(spec_path)


def _scan_spec_patterns(spec_path: str) -> tuple[list[str], dict[str, dict]]:
    """pyyaml-free fallback: scrape the forbidden_patterns list items."""
    patterns: list[str] = []
    try:
        in_block = False
        with open(spec_path) as fh:
            for line in fh:
                if re.match(r"\s*forbidden_patterns\s*:", line):
                    in_block = True
                    continue
                if in_block:
                    m = re.match(r"\s*-\s+(.+?)\s*$", line)
                    if m and ":" not in m.group(1):
                        patterns.append(m.group(1).strip().strip('"\''))
                    elif line.strip() and not line.lstrip().startswith("-"):
                        in_block = False
    except Exception:
        pass
    return patterns, {}


def _compile(pattern: str) -> re.Pattern:
    # Whole-token match: not preceded by a word char/dot, not followed by a word
    # char. Keeps `JL` from matching `JLE` and `runtime.panicIndex` from matching
    # a longer symbol, while allowing the dot inside call targets.
    return re.compile(r"(?<![A-Za-z0-9_.])" + re.escape(pattern) + r"(?![A-Za-z0-9_])")


def count_in_binary(go: str, binary: str, regexes: dict[str, re.Pattern]) -> dict[str, int]:
    """Stream `go tool objdump <binary>` and count whole-token pattern hits.

    Streamed line-by-line so a multi-hundred-MB disassembly is never materialised.
    A binary that cannot be disassembled returns an empty count (caller decides)."""
    counts = {p: 0 for p in regexes}
    try:
        proc = subprocess.Popen([go, "tool", "objdump", binary],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, bufsize=1)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: cannot objdump {binary}: {exc}", file=sys.stderr)
        return counts
    assert proc.stdout is not None
    for line in proc.stdout:
        for name, rx in regexes.items():
            if rx.search(line):
                counts[name] += 1
    proc.wait()
    return counts


def _resolve_expected(pattern: str, baseline_total: int,
                      declared: dict[str, dict]) -> tuple[float, str]:
    """(expected_removed, source) for one pattern."""
    d = declared.get(pattern)
    if d is None:
        return float(baseline_total), "ideal:full-elimination"
    if "count" in d:
        return float(d["count"]), "spec:count"
    if "pct" in d:
        return baseline_total * float(d["pct"]) / 100.0, "spec:pct"
    return float(baseline_total), "ideal:full-elimination"


def build_report(patterns: list[str], per_binary: dict[str, dict[str, dict[str, int]]],
                 declared: dict[str, dict], spec: str) -> dict:
    """per_binary: {binary_name: {'baseline': {pat:n}, 'patched': {pat:n}}}"""
    rows = []
    worst = False
    for pat in patterns:
        base_total = sum(v["baseline"].get(pat, 0) for v in per_binary.values())
        patch_total = sum(v["patched"].get(pat, 0) for v in per_binary.values())
        actual = base_total - patch_total
        expected, source = _resolve_expected(pat, base_total, declared)
        delta = actual - expected
        if expected > 0:
            achievement = round(100.0 * actual / expected, 2)
        else:
            achievement = 100.0 if actual == 0 else None
        removal_pct = round(100.0 * actual / base_total, 2) if base_total > 0 else None
        if actual < 0:
            worst = True
        rows.append({
            "pattern": pat,
            "baseline_count": base_total,
            "patched_count": patch_total,
            "actual_removed": actual,
            "removal_pct": removal_pct,
            "expected_removed": round(expected, 2),
            "expected_source": source,
            "delta": round(delta, 2),
            "achievement_pct": achievement,
            "per_binary": {
                name: {
                    "baseline": v["baseline"].get(pat, 0),
                    "patched": v["patched"].get(pat, 0),
                    "removed": v["baseline"].get(pat, 0) - v["patched"].get(pat, 0),
                }
                for name, v in per_binary.items()
            },
        })
    return {
        "spec": spec,
        "disassembler": "go tool objdump",
        "n_binaries": len(per_binary),
        "binaries": sorted(per_binary.keys()),
        "patterns": patterns,
        "any_regression": worst,
        "rows": rows,
    }


def render_markdown(report: dict) -> str:
    L = ["## Targeted-Instruction Reduction (assembly delta)", ""]
    L.append(f"- **Spec**: `{report['spec']}`")
    L.append(f"- **Disassembler**: {report['disassembler']}")
    L.append(f"- **Binaries** ({report['n_binaries']}): "
             f"{', '.join(report['binaries']) or '(none)'}")
    if not report["patterns"]:
        L.append("")
        L.append("_No targeted instruction patterns declared in the spec "
                 "(`optimization_firing.forbidden_patterns`); nothing to measure._")
        return "\n".join(L) + "\n"
    L.append("")
    L.append("| Instruction | Baseline | Patched | Removed (actual) | Removal % | "
             "Expected (ideal) | Δ vs ideal | Achievement | Source |")
    L.append("|-------------|--------:|-------:|------:|------:|------:|------:|------:|--------|")
    for r in report["rows"]:
        rem_pct = "n/a" if r["removal_pct"] is None else f"{r['removal_pct']:.1f}%"
        ach = "n/a" if r["achievement_pct"] is None else f"{r['achievement_pct']:.1f}%"
        L.append(
            f"| `{r['pattern']}` | {r['baseline_count']} | {r['patched_count']} | "
            f"{r['actual_removed']:+d} | {rem_pct} | {r['expected_removed']:.0f} | "
            f"{r['delta']:+.0f} | {ach} | {r['expected_source']} |")
    L.append("")
    if any(r["expected_source"] == "ideal:full-elimination" for r in report["rows"]):
        L.append("> Rows tagged `ideal:full-elimination` had no spec-declared "
                 "`expected_reductions`, so the ideal is *every* targeted instruction "
                 "in the binary — an aspirational upper bound, not a spec target. "
                 "`Removed (actual)` and `Removal %` are the measured effect.")
        L.append("")
    if report["any_regression"]:
        L.append("> ⚠ A targeted instruction class **grew** under the patch "
                 "(`Removed (actual)` is negative) — the optimization emitted more "
                 "of an instruction it was meant to remove.")
        L.append("")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Report targeted-instruction reduction "
                                             "(baseline vs patched) for an optimization.")
    ap.add_argument("--go", default="go", help="path to the go binary (for `go tool objdump`)")
    ap.add_argument("--spec", help="spec YAML — reads forbidden_patterns + expected_reductions")
    ap.add_argument("--pattern", action="append", default=[],
                    help="targeted instruction pattern (repeatable); overrides spec patterns")
    ap.add_argument("--binary", action="append", default=[], metavar="NAME=BASE:PATCHED",
                    help="a baseline:patched binary pair to disassemble (repeatable)")
    ap.add_argument("--json", help="write the report JSON here")
    ap.add_argument("--output", help="write the markdown summary here")
    ap.add_argument("--require", action="store_true",
                    help="exit 2 if any targeted instruction class grew under the patch")
    args = ap.parse_args(argv)

    declared: dict[str, dict] = {}
    patterns: list[str] = list(args.pattern)
    if args.spec:
        spec_patterns, declared = _load_spec_patterns(args.spec)
        if not patterns:
            patterns = spec_patterns
    # De-dup, preserve order.
    seen: set[str] = set()
    patterns = [p for p in patterns if not (p in seen or seen.add(p))]

    regexes = {p: _compile(p) for p in patterns}

    per_binary: dict[str, dict[str, dict[str, int]]] = {}
    for item in args.binary:
        if "=" not in item or ":" not in item.split("=", 1)[1]:
            print(f"WARNING: ignoring --binary '{item}' (expected NAME=BASE:PATCHED)",
                  file=sys.stderr)
            continue
        name, pair = item.split("=", 1)
        base, patched = pair.split(":", 1)
        if not patterns:
            per_binary[name] = {"baseline": {}, "patched": {}}
            continue
        per_binary[name] = {
            "baseline": count_in_binary(args.go, base, regexes),
            "patched": count_in_binary(args.go, patched, regexes),
        }

    report = build_report(patterns, per_binary, declared,
                          spec=(args.spec or "unknown"))
    md = render_markdown(report)
    if args.json:
        json.dump(report, open(args.json, "w"), indent=2)
    if args.output:
        open(args.output, "w").write(md)
    print(md)
    print("```json")
    print(json.dumps(report, indent=2))
    print("```")
    return 2 if (args.require and report["any_regression"]) else 0


if __name__ == "__main__":
    sys.exit(main())
