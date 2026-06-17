#!/usr/bin/env python3
"""
aggregate_frontend_scores.py — combine per-benchmark frontend tiered scores into
one aggregate verdict for the crivo2 compiler-optimization pipeline.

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
* Each workload contributes EQUALLY (we average sign-normalized
  ``improvement_pct`` per metric across workloads — never raw counters, which
  would let a high-instruction workload dominate).
* Tier sub-scores, tier weights, the weighted headline score, and the verdict are
  recomputed with the SAME tier weights and decision policy as
  ``frontend_tiered_score`` (IPC/T0 authoritative).
* Safety override: if ANY individual workload's verdict is ``REJECT`` (e.g. a
  clear IPC regression on one workload that the mean would otherwise mask), the
  aggregate verdict is forced to ``REJECT``.
* Degrades gracefully: with a single input (HotelReservation only) the aggregate
  equals that workload's score, so a frontend-benchmark provisioning/build
  failure never changes today's behavior.

Usage
-----
    aggregate_frontend_scores.py \
        --score hotelreservation=/tmp/crivo2/scores/hotelreservation.json \
        --score scheduler_perf=/tmp/crivo2/scores/scheduler_perf.json \
        --score apiserver=/tmp/crivo2/scores/apiserver.json \
        --spec my_opt.yaml \
        --json /tmp/crivo2/frontend_score.json \
        --benchmarks-json /tmp/crivo2/benchmarks.json \
        --output /tmp/crivo2/frontend_score.md

Inputs that are missing/unreadable are skipped. Exit code is 2 on REJECT, else 0.
Stdlib only.
"""
from __future__ import annotations

import argparse
import json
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


def _metric_improvements(score: dict) -> dict[str, float]:
    """metric name -> improvement_pct from a frontend_tiered_score JSON."""
    out: dict[str, float] = {}
    for m in score.get("metrics", []) or []:
        name = m.get("metric")
        if name is None or "improvement_pct" not in m:
            continue
        try:
            out[name] = float(m["improvement_pct"])
        except (TypeError, ValueError):
            continue
    return out


def aggregate(named_scores: list[tuple[str, dict]], spec: str,
              cfg: dict | None = None) -> tuple[dict, list[dict]]:
    cfg = {**fts.DEFAULTS, **(cfg or {})}

    # Per-workload improvements keyed by metric.
    per_metric: dict[str, list[float]] = {}
    per_bench: list[dict] = []
    any_reject = False
    reject_names: list[str] = []
    for name, score in named_scores:
        imps = _metric_improvements(score)
        for metric, val in imps.items():
            per_metric.setdefault(metric, []).append(val)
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

    # Build aggregate metric results (equal weight per workload).
    results: list[dict] = []
    for tier, spec_t in fts.TIERS.items():
        for metric in spec_t["metrics"]:
            vals = per_metric.get(metric)
            if not vals:
                continue
            imp = mean(vals)
            results.append({
                "metric": metric, "tier": tier,
                "unit": ("IPC" if metric == "IPC" else "MPKI"),
                "improvement_pct": round(imp, 4),
                "n_workloads": len(vals),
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

    payload = {
        "spec": spec,
        "weighted_score": round(weighted, 4),
        "verdict": verdict,
        "reason": reason,
        "tier_scores": {t: round(v, 4) for t, v in tier_scores.items()},
        "tier_weights": {t: round(norm_w.get(t, 0.0), 4) for t in fts.TIERS},
        "metrics": results,
        "ipc_improvement_pct": round(ipc_imp, 4),
        "n_workloads": len(named_scores),
        "workloads": [n for n, _ in named_scores],
        "per_benchmark": per_bench,
    }
    return payload, per_bench


def render_markdown(payload: dict) -> str:
    emoji = {"ACCEPT": "✅", "NEUTRAL": "➖", "REJECT": "❌"}.get(payload["verdict"], "")
    L = [f"## 🎯 Aggregate Frontend Score — verdict: {emoji} **{payload['verdict']}**", ""]
    L.append(f"- **Spec**: `{payload['spec']}`")
    L.append(f"- **Workloads** ({payload['n_workloads']}): "
             f"{', '.join(payload['workloads']) or '(none)'}")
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
    L.append("### Aggregate per-metric (equal weight per workload)")
    L.append("| Tier | Metric | Improvement | # workloads |")
    L.append("|------|--------|------------:|------------:|")
    for r in payload.get("metrics", []):
        L.append(f"| {r['tier']} | {r['metric']} | {r['improvement_pct']:+.2f}% | "
                 f"{r['n_workloads']} |")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Aggregate per-benchmark frontend scores.")
    ap.add_argument("--score", action="append", default=[], metavar="NAME=PATH",
                    help="a named per-benchmark frontend_tiered_score JSON (repeatable)")
    ap.add_argument("--spec", default="unknown", help="optimization spec name/id")
    ap.add_argument("--json", help="write aggregate score JSON here")
    ap.add_argument("--benchmarks-json", help="write the per-benchmark summary list here")
    ap.add_argument("--output", help="write markdown summary here")
    args = ap.parse_args(argv)

    named_scores: list[tuple[str, dict]] = []
    for item in args.score:
        if "=" not in item:
            print(f"⚠ ignoring --score '{item}' (expected NAME=PATH)", file=sys.stderr)
            continue
        name, path = item.split("=", 1)
        score = _load(path)
        if score is None:
            print(f"⚠ skipping '{name}': no readable score at {path}", file=sys.stderr)
            continue
        named_scores.append((name, score))

    if not named_scores:
        print("no per-benchmark scores available to aggregate", file=sys.stderr)
        return 0

    payload, per_bench = aggregate(named_scores, spec=args.spec)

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
