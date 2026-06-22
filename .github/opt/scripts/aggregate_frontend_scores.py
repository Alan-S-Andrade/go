#!/usr/bin/env python3
"""
aggregate_frontend_scores.py — combine per-benchmark frontend tiered scores into
one aggregate verdict for the opt compiler-optimization pipeline.

The pipeline now measures the patched compiler across several frontend-bound
workloads (HotelReservation + the compiler-sensitive Kubernetes benchmarks
scheduler_perf and apiserver). Each workload is scored independently by
``frontend_tiered_score.py`` (baseline vs patched, work-normalized, noise-banded).
This tool merges those per-workload scores into a single aggregate score that has
the **same JSON schema** ``frontend_tiered_score.py`` emits, so the downstream
``expectation_check.py`` gate and the orchestrator keep working unchanged — they
just now judge the optimization across all workloads instead of one.

Aggregation rules
-----------------
* Each workload contributes EQUALLY via the **geometric mean** of its per-metric
  oriented ratios (``patched/baseline`` for higher-is-better metrics like IPC,
  ``baseline/patched`` for the lower-is-better MPKI metrics — so a ratio ``>1``
  always means "patched is better"). The geomean of the per-workload ratios is
  converted back to an ``improvement_pct = (geomean - 1) * 100``. Ratios (never
  raw counters) are used so a high-instruction workload cannot dominate, and the
  geometric mean keeps the aggregate scale-invariant across workloads.
* Tier sub-scores, tier weights, the weighted headline score, and the verdict are
  recomputed with the SAME tier weights and decision policy as
  ``frontend_tiered_score`` (IPC/T0 authoritative).
* Safety override: if ANY individual workload's verdict is ``REJECT`` (e.g. a
  clear IPC regression on one workload that the mean would otherwise mask), the
  aggregate verdict is forced to ``REJECT``.
* Coverage gate: the pipeline declares the workloads it *expects* to run with
  ``--expected NAME`` (repeatable). Whatever is missing from the actual
  ``--score`` inputs is reported as ``missing_workloads`` and the aggregate is
  marked ``coverage_complete: false``. With ``--require-coverage`` an incomplete
  suite forces the verdict to ``REJECT`` — so an optimization can never be
  ACCEPTED having only been measured on a subset (e.g. HotelReservation alone
  because the Kubernetes/etcd workloads failed to provision). The REJECT reason
  is explicitly tagged as a *coverage* failure (``incomplete_coverage: true``),
  distinct from a measured performance regression, so the orchestrator can tell
  an infra/provisioning gap from a real slowdown.
* Without ``--require-coverage`` it degrades gracefully: with a single input
  (HotelReservation only) the aggregate equals that workload's score.

Usage
-----
    aggregate_frontend_scores.py \
        --score hotelreservation=/tmp/opt/scores/hotelreservation.json \
        --score scheduler_perf=/tmp/opt/scores/scheduler_perf.json \
        --score apiserver=/tmp/opt/scores/apiserver.json \
        --spec my_opt.yaml \
        --json /tmp/opt/frontend_score.json \
        --benchmarks-json /tmp/opt/benchmarks.json \
        --output /tmp/opt/frontend_score.md

Inputs that are missing/unreadable are skipped. Exit code is 2 on REJECT, else 0.
Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from statistics import mean

# Reuse the tier definitions and the decision policy so the aggregate is scored
# identically to a single-workload score.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import frontend_tiered_score as fts  # noqa: E402


def _load(path: str) -> dict | None:
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return None


def _metric_ratios(score: dict) -> dict[str, float]:
    """metric name -> oriented patched/baseline ratio (>1 == patched better).

    Computed from the raw ``baseline``/``patched`` per-metric means that
    ``frontend_tiered_score`` records, so the aggregate can take a geometric mean
    of ratios across workloads. Metrics with a missing or non-positive baseline or
    patched value are skipped (a geometric mean is undefined for <= 0).
    """
    out: dict[str, float] = {}
    for m in score.get("metrics", []) or []:
        name = m.get("metric")
        if name is None:
            continue
        try:
            base = float(m["baseline"])
            patched = float(m["patched"])
        except (KeyError, TypeError, ValueError):
            continue
        if base <= 0 or patched <= 0:
            continue
        higher_better = name in fts.HIGHER_IS_BETTER
        ratio = (patched / base) if higher_better else (base / patched)
        if ratio <= 0 or not math.isfinite(ratio):
            continue
        out[name] = ratio
    return out


def aggregate(named_scores: list[tuple[str, dict]], spec: str,
              cfg: dict | None = None,
              expected: list[str] | None = None,
              require_coverage: bool = False) -> tuple[dict, list[dict]]:
    cfg = {**fts.DEFAULTS, **(cfg or {})}
    clamp = float(cfg["clamp_pct"])

    # Per-workload oriented ratios keyed by metric (>1 == patched better).
    per_metric: dict[str, list[float]] = {}
    # Per-metric, per-benchmark improvement_pct (so the judge can require a gain
    # "across the board" — i.e. on every workload, not just the geomean average).
    per_metric_bench: dict[str, list[tuple[str, float]]] = {}
    per_bench: list[dict] = []
    any_reject = False
    reject_names: list[str] = []
    for name, score in named_scores:
        ratios = _metric_ratios(score)
        for metric, val in ratios.items():
            per_metric.setdefault(metric, []).append(val)
            imp_bench = max(-clamp, min(clamp, (val - 1.0) * 100.0))
            per_metric_bench.setdefault(metric, []).append((name, round(imp_bench, 4)))
        verdict = score.get("verdict", "NEUTRAL")
        if verdict == "REJECT":
            any_reject = True
            reject_names.append(name)
        per_bench.append({
            "name": name,
            "verdict": verdict,
            "weighted_score": score.get("weighted_score"),
            "ipc_improvement_pct": score.get("ipc_improvement_pct"),
            "reason": score.get("reason", ""),
        })

    # Build aggregate metric results: geometric mean of the per-workload ratios,
    # converted back to a clamped improvement_pct (equal weight per workload).
    results: list[dict] = []
    for tier, spec_t in fts.TIERS.items():
        for metric in spec_t["metrics"]:
            vals = per_metric.get(metric)
            if not vals:
                continue
            geomean = math.exp(mean(math.log(v) for v in vals))
            imp = (geomean - 1.0) * 100.0
            imp = max(-clamp, min(clamp, imp))
            results.append({
                "metric": metric, "tier": tier,
                "unit": ("IPC" if metric == "IPC" else "MPKI"),
                "improvement_pct": round(imp, 4),
                "geomean_ratio": round(geomean, 6),
                "n_workloads": len(vals),
                "workloads": {bn: bi for bn, bi in per_metric_bench.get(metric, [])},
            })

    tier_scores: dict[str, float] = {}
    for tier in fts.TIERS:
        members = [r["improvement_pct"] for r in results if r["tier"] == tier]
        if members:
            tier_scores[tier] = mean(members)

    tier_w = {t: fts.TIERS[t]["weight"] for t in fts.TIERS}
    present = {t: tier_w[t] for t in tier_scores}
    wsum = sum(present.values()) or 1.0
    norm_w = {t: w / wsum for t, w in present.items()}
    weighted = sum(tier_scores[t] * norm_w[t] for t in tier_scores)

    ipc_imp = next((r["improvement_pct"] for r in results if r["metric"] == "IPC"), 0.0)
    ipc_present = any(r["metric"] == "IPC" for r in results)

    verdict, reason = fts._decide(weighted, ipc_imp, ipc_present, [], cfg)

    # Safety override: a clear regression on any single workload rejects.
    if any_reject and verdict != "REJECT":
        verdict = "REJECT"
        reason = (f"Aggregate within tolerance ({reason}) but workload(s) "
                  f"{', '.join(reject_names)} individually regressed (REJECT); "
                  f"rejecting to avoid masking a per-workload regression.")

    # Coverage gate: compare the workloads that actually produced a score against
    # the suite the pipeline expected. A missing workload means we could not
    # measure the patch on part of the suite (build/provision/perf failure).
    present_workloads = [n for n, _ in named_scores]
    expected_workloads = list(expected) if expected else list(present_workloads)
    missing_workloads = [w for w in expected_workloads if w not in present_workloads]
    coverage_complete = not missing_workloads
    incomplete_coverage = False
    if require_coverage and missing_workloads:
        incomplete_coverage = True
        if verdict != "REJECT":
            verdict = "REJECT"
            reason = (
                "Incomplete suite coverage: the patched compiler was not measured "
                f"on {', '.join(missing_workloads)} (expected "
                f"{len(expected_workloads)} workloads, got {len(present_workloads)}: "
                f"{', '.join(present_workloads) or 'none'}). Refusing to certify an "
                "optimization across a partial suite; rejecting until every expected "
                "workload runs. NOTE: this is a coverage/provisioning failure, not a "
                "measured performance regression."
            )
        else:
            reason = (
                f"{reason} Additionally, suite coverage is incomplete: missing "
                f"{', '.join(missing_workloads)}."
            )

    payload = {
        "spec": spec,
        "aggregation": "geomean",
        "weighted_score": round(weighted, 4),
        "verdict": verdict,
        "reason": reason,
        "tier_scores": {t: round(v, 4) for t, v in tier_scores.items()},
        "tier_weights": {t: round(norm_w.get(t, 0.0), 4) for t in fts.TIERS},
        "metrics": results,
        "ipc_improvement_pct": round(ipc_imp, 4),
        "n_workloads": len(named_scores),
        "workloads": present_workloads,
        "expected_workloads": expected_workloads,
        "missing_workloads": missing_workloads,
        "coverage_complete": coverage_complete,
        "incomplete_coverage": incomplete_coverage,
        "per_benchmark": per_bench,
    }
    return payload, per_bench


def render_markdown(payload: dict) -> str:
    L = [f"## Aggregate Frontend Score — verdict: **{payload['verdict']}**", ""]
    L.append(f"- **Spec**: `{payload['spec']}`")
    L.append(f"- **Workloads** ({payload['n_workloads']}): "
             f"{', '.join(payload['workloads']) or '(none)'}")
    expected = payload.get("expected_workloads") or payload["workloads"]
    missing = payload.get("missing_workloads") or []
    cov_icon = "✅" if payload.get("coverage_complete", True) else "❌"
    L.append(f"- **Suite coverage**: {cov_icon} {len(payload['workloads'])}/"
             f"{len(expected)} expected"
             + (f" — **missing: {', '.join(missing)}**" if missing else ""))
    L.append(f"- **Weighted frontend score**: **{payload['weighted_score']:+.3f}** "
             f"(positive = patched better)")
    L.append(f"- **IPC (T0) improvement**: **{payload['ipc_improvement_pct']:+.2f}%**")
    L.append(f"- **Reason**: {payload['reason']}")
    L.append("")
    L.append("### Per-workload verdicts")
    L.append("| Workload | Verdict | IPC Δ% | Weighted |")
    L.append("|----------|:-------:|------:|---------:|")
    for b in payload.get("per_benchmark", []):
        ipc = b.get("ipc_improvement_pct")
        ws = b.get("weighted_score")
        ipc_s = f"{ipc:+.2f}%" if isinstance(ipc, (int, float)) else "n/a"
        ws_s = f"{ws:+.3f}" if isinstance(ws, (int, float)) else "n/a"
        L.append(f"| {b['name']} | {b.get('verdict', 'n/a')} | {ipc_s} | {ws_s} |")
    L.append("")
    L.append("### Aggregate per-metric (geometric mean of per-workload ratios)")
    L.append("| Tier | Metric | Geomean ratio | Improvement | # workloads |")
    L.append("|------|--------|------------:|------------:|------------:|")
    for r in payload.get("metrics", []):
        L.append(f"| {r['tier']} | {r['metric']} | {r.get('geomean_ratio', float('nan')):.4f} | "
                 f"{r['improvement_pct']:+.2f}% | {r['n_workloads']} |")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Aggregate per-benchmark frontend scores.")
    ap.add_argument("--score", action="append", default=[], metavar="NAME=PATH",
                    help="a named per-benchmark frontend_tiered_score JSON (repeatable)")
    ap.add_argument("--expected", action="append", default=[], metavar="NAME",
                    help="name of a workload the suite is EXPECTED to measure "
                         "(repeatable). Any expected workload absent from --score "
                         "is reported as missing coverage.")
    ap.add_argument("--require-coverage", action="store_true",
                    help="force the aggregate verdict to REJECT when any --expected "
                         "workload is missing (so a partial suite can never ACCEPT).")
    ap.add_argument("--spec", default="unknown", help="optimization spec name/id")
    ap.add_argument("--json", help="write aggregate score JSON here")
    ap.add_argument("--benchmarks-json", help="write the per-benchmark summary list here")
    ap.add_argument("--output", help="write markdown summary here")
    args = ap.parse_args(argv)

    named_scores: list[tuple[str, dict]] = []
    for item in args.score:
        if "=" not in item:
            print(f"WARNING: ignoring --score '{item}' (expected NAME=PATH)", file=sys.stderr)
            continue
        name, path = item.split("=", 1)
        score = _load(path)
        if score is None:
            print(f"WARNING: skipping '{name}': no readable score at {path}", file=sys.stderr)
            continue
        named_scores.append((name, score))

    if not named_scores:
        print("no per-benchmark scores available to aggregate", file=sys.stderr)
        # With coverage enforcement and a declared expectation, "nothing measured"
        # is itself a hard REJECT — emit a minimal payload so downstream gates see it.
        if args.require_coverage and args.expected:
            payload = {
                "spec": args.spec, "aggregation": "geomean", "weighted_score": 0.0,
                "verdict": "REJECT",
                "reason": ("Incomplete suite coverage: no workload produced a score "
                           f"(expected {', '.join(args.expected)}). This is a "
                           "coverage/provisioning failure, not a measured regression."),
                "tier_scores": {}, "tier_weights": {}, "metrics": [],
                "ipc_improvement_pct": 0.0, "n_workloads": 0, "workloads": [],
                "expected_workloads": list(args.expected),
                "missing_workloads": list(args.expected),
                "coverage_complete": False, "incomplete_coverage": True,
                "per_benchmark": [],
            }
            if args.json:
                json.dump(payload, open(args.json, "w"), indent=2)
            if args.output:
                open(args.output, "w").write(render_markdown(payload))
            return 2
        return 0

    payload, per_bench = aggregate(named_scores, spec=args.spec,
                                   expected=args.expected or None,
                                   require_coverage=args.require_coverage)

    if args.json:
        json.dump(payload, open(args.json, "w"), indent=2)
    if args.benchmarks_json:
        json.dump(per_bench, open(args.benchmarks_json, "w"), indent=2)
    md = render_markdown(payload)
    if args.output:
        open(args.output, "w").write(md)

    print(md)
    print("```json")
    print(json.dumps(payload, indent=2))
    print("```")
    return 2 if payload["verdict"] == "REJECT" else 0


if __name__ == "__main__":
    sys.exit(main())
