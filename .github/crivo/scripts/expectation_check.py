#!/usr/bin/env python3
"""
expectation_check.py — Deterministic spec-declared expected-gains gate.

A Crivo spec may declare the *expected gains* of an optimization, e.g.:

    expected_gains:
      mode: all                 # all | any   (default: all)
      scope: all_benchmarks     # aggregate (default) | all_benchmarks
      metrics:
        - metric: L1i MPKI
          min_pct: 0.5          # require >= +0.5% sign-normalized improvement

This gate verifies ONLY those declared gains against the measured frontend
tiered score (frontend_tiered_score.py's JSON, or the merged
aggregate_frontend_scores.py JSON). It does not re-judge the whole optimization —
that is exactly the point: the spec author states what success means, and the
pipeline checks precisely that.

When ``scope: all_benchmarks`` (or a per-metric ``across_all_benchmarks: true``),
the gain must hold on EVERY measured workload — read from the aggregate's
per-metric ``workloads`` map — not just on the geomean aggregate. This encodes
"the reduction must happen across the board".

Verdict:
  ACCEPT  — expected_gains declared AND satisfied (mode=all → every gain met;
            mode=any → at least one met).
  REJECT  — expected_gains declared but NOT satisfied (a required gain was not
            met, or its metric could not be measured / has no counter).
  NONE    — the spec declares no expected_gains. The caller (orchestrator)
            falls back to the overall frontend_score verdict.

The measured improvement for each metric is read from frontend_score.json's
`metrics` list (`improvement_pct`, already sign-normalized so + == patched is
better, work-normalized per-instruction, and noise-banded).

Usage:
    expectation_check.py --spec path/to/spec.yaml \
        --score /tmp/crivo2/frontend_score.json \
        [--json /tmp/crivo2/expectation.json] \
        [--output /tmp/crivo2/expectation.md]

Exit code: 0 for ACCEPT or NONE, 2 for REJECT (so the gate can be used in a
shell `if`). Absence of the score file with declared gains → REJECT (we cannot
confirm the gain, so we do not accept).
"""
from __future__ import annotations

import argparse
import json
import sys

try:
    import yaml
except Exception:  # pragma: no cover - yaml is always available in the venv
    yaml = None


# Metric-name normalization so a spec can write "branch mpki", "Branch-MPKI",
# "branch_mpki", etc. and still match the canonical score metric "Branch MPKI".
def _norm(name: str) -> str:
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def load_expected_gains(spec_path: str) -> dict | None:
    """Return the parsed expected_gains block, or None if absent/empty."""
    if yaml is None:
        return None
    try:
        with open(spec_path) as fh:
            spec = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        return None
    except Exception:
        return None
    eg = spec.get("expected_gains") if isinstance(spec, dict) else None
    if not eg or not isinstance(eg, dict):
        return None
    metrics = eg.get("metrics") or []
    if not metrics:
        return None
    return eg


def load_measured(score_path: str) -> dict[str, float] | None:
    """Map normalized-metric-name -> measured improvement_pct, or None if the
    score file is missing/unreadable (perf unavailable)."""
    try:
        with open(score_path) as fh:
            score = json.load(fh)
    except Exception:
        return None
    out: dict[str, float] = {}
    for m in score.get("metrics", []) or []:
        name = m.get("metric")
        if name is None or "improvement_pct" not in m:
            continue
        try:
            out[_norm(name)] = float(m["improvement_pct"])
        except (TypeError, ValueError):
            continue
    # IPC is also exposed at the top level for convenience.
    if "ipc_improvement_pct" in score and _norm("IPC") not in out:
        try:
            out[_norm("IPC")] = float(score["ipc_improvement_pct"])
        except (TypeError, ValueError):
            pass
    return out


def load_measured_per_workload(score_path: str) -> dict[str, dict[str, float]] | None:
    """Map normalized-metric-name -> {benchmark: improvement_pct}, read from the
    aggregate score's per-metric ``workloads`` map. None if missing/unreadable.

    This is what the ``scope: all_benchmarks`` gate uses to require a declared
    gain on every workload, not just on the geomean aggregate.
    """
    try:
        with open(score_path) as fh:
            score = json.load(fh)
    except Exception:
        return None
    out: dict[str, dict[str, float]] = {}
    for m in score.get("metrics", []) or []:
        name = m.get("metric")
        wl = m.get("workloads")
        if name is None or not isinstance(wl, dict):
            continue
        per: dict[str, float] = {}
        for bench, val in wl.items():
            try:
                per[str(bench)] = float(val)
            except (TypeError, ValueError):
                continue
        if per:
            out[_norm(name)] = per
    return out


def evaluate(expected: dict | None,
             measured: dict[str, float] | None,
             per_workload: dict[str, dict[str, float]] | None = None) -> dict:
    """Produce the expectation verdict payload.

    If the spec's expected_gains declares ``scope: all_benchmarks``, each gain
    must be met on EVERY measured workload (not just on the geomean aggregate) —
    i.e. the reduction must happen "across the board". Otherwise a gain is judged
    against the aggregate improvement only.
    """
    if not expected:
        return {
            "verdict": "NONE",
            "declared": False,
            "mode": None,
            "reason": "Spec declares no expected_gains; fall back to the "
                      "overall frontend_score verdict.",
            "checks": [],
        }

    mode = str(expected.get("mode", "all")).strip().lower()
    if mode not in ("all", "any"):
        mode = "all"

    scope = str(expected.get("scope", "aggregate")).strip().lower()
    all_benches = scope in ("all_benchmarks", "all-benchmarks", "allbenchmarks",
                            "per_benchmark", "across_all_benchmarks")

    checks: list[dict] = []
    score_missing = measured is None
    measured = measured or {}
    per_workload = per_workload or {}

    for item in expected.get("metrics", []) or []:
        if not isinstance(item, dict):
            continue
        metric = item.get("metric", "")
        try:
            min_pct = float(item.get("min_pct", 0.0))
        except (TypeError, ValueError):
            min_pct = 0.0
        key = _norm(metric)

        # Per-metric override lets a single gain opt in/out of across-the-board.
        metric_all = all_benches
        if "across_all_benchmarks" in item:
            metric_all = bool(item.get("across_all_benchmarks"))

        if metric_all:
            wl = per_workload.get(key, {})
            present = bool(wl)
            unmet = sorted(b for b, v in wl.items() if v < min_pct)
            # Met only if every measured workload reduces the metric by min_pct.
            met = bool(present and not unmet and not score_missing)
            actual = (min(wl.values()) if present else None)  # worst workload
            checks.append({
                "metric": metric,
                "min_pct": min_pct,
                "actual_pct": (round(actual, 4) if actual is not None else None),
                "present": present,
                "met": met,
                "scope": "all_benchmarks",
                "workloads": {b: round(v, 4) for b, v in sorted(wl.items())},
                "unmet_workloads": unmet,
            })
        else:
            present = key in measured
            actual = measured.get(key)
            met = bool(present and actual is not None and actual >= min_pct)
            checks.append({
                "metric": metric,
                "min_pct": min_pct,
                "actual_pct": (round(actual, 4) if actual is not None else None),
                "present": present,
                "met": met,
                "scope": "aggregate",
            })

    n_met = sum(1 for c in checks if c["met"])
    n_total = len(checks)
    if n_total == 0:
        return {
            "verdict": "NONE",
            "declared": False,
            "mode": mode,
            "reason": "expected_gains declared no concrete metrics; falling "
                      "back to the overall frontend_score verdict.",
            "checks": [],
        }

    satisfied = (n_met == n_total) if mode == "all" else (n_met >= 1)
    verdict = "ACCEPT" if satisfied else "REJECT"

    def fmt(c: dict) -> str:
        a = c["actual_pct"]
        a_s = f"{a:+.2f}%" if a is not None else ("n/a" if c["present"] else "unmeasured")
        if c.get("scope") == "all_benchmarks":
            n_wl = len(c.get("workloads", {}))
            tag = f"worst-of-{n_wl} {a_s}" if c["present"] else a_s
            if c.get("unmet_workloads"):
                tag += f" (unmet on: {', '.join(c['unmet_workloads'])})"
            return (f"{metric_label(c)} {tag} vs required >= +{c['min_pct']:.2f}% "
                    f"on every benchmark [{'met' if c['met'] else 'unmet'}]")
        return f"{c['metric']} {a_s} vs required >= +{c['min_pct']:.2f}% " \
               f"[{'met' if c['met'] else 'unmet'}]"

    detail = "; ".join(fmt(c) for c in checks)
    if score_missing:
        reason = (f"Expected gains could not be confirmed — no measured "
                  f"frontend score available (perf missing). Required "
                  f"(mode={mode}): {detail}.")
    else:
        reason = (f"Expected gains {'met' if satisfied else 'not met'} "
                  f"(mode={mode}, {n_met}/{n_total} satisfied): {detail}.")

    return {
        "verdict": verdict,
        "declared": True,
        "mode": mode,
        "scope": scope,
        "n_met": n_met,
        "n_total": n_total,
        "reason": reason,
        "checks": checks,
    }


def metric_label(c: dict) -> str:
    return str(c.get("metric", ""))


def render_markdown(payload: dict) -> str:
    L = [f"## Expected-gains gate — verdict: **{payload['verdict']}**", ""]
    if not payload.get("declared"):
        L.append(f"- {payload['reason']}")
        return "\n".join(L) + "\n"
    scope = payload.get("scope", "aggregate")
    scope_note = " — required on **every benchmark**" if scope.startswith("all") or scope == "per_benchmark" else ""
    L.append(f"- **Mode**: `{payload.get('mode')}` "
             f"({payload.get('n_met', 0)}/{payload.get('n_total', 0)} gains met){scope_note}")
    L.append(f"- **Reason**: {payload['reason']}")
    L.append("")
    L.append("| Metric | Required | Measured | Result |")
    L.append("|--------|---------:|---------:|:------:|")
    for c in payload["checks"]:
        a = c["actual_pct"]
        a_s = (f"{a:+.2f}%" if a is not None
               else ("n/a" if c["present"] else "unmeasured"))
        if c.get("scope") == "all_benchmarks" and c.get("present"):
            a_s = f"worst {a_s}"
        res = "met" if c["met"] else "unmet"
        L.append(f"| {c['metric']} | +{c['min_pct']:.2f}% | {a_s} | {res} |")
    # Per-workload breakdown for across-the-board gains.
    for c in payload["checks"]:
        if c.get("scope") != "all_benchmarks":
            continue
        wl = c.get("workloads") or {}
        if not wl:
            continue
        L.append("")
        L.append(f"### `{c['metric']}` per benchmark (required >= +{c['min_pct']:.2f}% on each)")
        L.append("| Benchmark | Improvement | Result |")
        L.append("|-----------|------------:|:------:|")
        for b, v in wl.items():
            ok = "met" if v >= c["min_pct"] else "unmet"
            L.append(f"| {b} | {v:+.2f}% | {ok} |")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Spec-declared expected-gains gate.")
    ap.add_argument("--spec", required=True, help="path to the Crivo spec YAML")
    ap.add_argument("--score", required=True,
                    help="path to frontend_tiered_score.py JSON output")
    ap.add_argument("--json", help="write the expectation verdict JSON here")
    ap.add_argument("--output", help="write a markdown summary here")
    args = ap.parse_args(argv)

    expected = load_expected_gains(args.spec)
    measured = load_measured(args.score)
    per_workload = load_measured_per_workload(args.score)
    payload = evaluate(expected, measured, per_workload)

    if args.json:
        with open(args.json, "w") as fh:
            json.dump(payload, fh, indent=2)
    md = render_markdown(payload)
    if args.output:
        with open(args.output, "w") as fh:
            fh.write(md)

    print(md)
    print("```json")
    print(json.dumps(payload, indent=2))
    print("```")

    return 2 if payload["verdict"] == "REJECT" else 0


if __name__ == "__main__":
    sys.exit(main())
