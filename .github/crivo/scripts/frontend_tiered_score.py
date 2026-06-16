#!/usr/bin/env python3
"""
frontend_tiered_score.py — Tiered verdict metric for frontend-bound applications.

Computes a single weighted "frontend score" comparing a *patched* compiler/build
against a *baseline*, from `perf stat` profiling output. The score is dominated by
IPC and then by frontend-relevant miss metrics, in three tiers:

    T0 (heaviest):  IPC                               -> instructions / cycles
    T1 (frontend):  L1i MPKI                          -> L1-icache-load-misses
                    L1-iTLB MPKI                      -> iTLB-load-misses
                    Branch-prediction MPKI            -> branch-misses
    T2 (secondary): L2i MPKI                          -> l2_rqsts.code_rd_miss (raw r2424)
                    LLC-load MPKI                     -> LLC-load-misses
                    BTB MPKI                          -> baclears.any

MPKI = misses / instructions * 1000. For IPC higher is better; for every MPKI
lower is better. Each metric is converted to a *signed improvement percent*
(positive == patched is better), averaged within its tier, then combined with
tier weights (T0 >> T1 > T2) into one headline score.

The score is the deliverable; a recommended verdict (ACCEPT / NEUTRAL / REJECT)
is also emitted. For frontend apps IPC is authoritative: a clear IPC regression
forces REJECT regardless of the lower tiers, and changes within the noise band
never trigger a rejection.

Usage
-----
    # explicit files (repeat flags for multiple trials -> noise band)
    frontend_tiered_score.py \
        --baseline base1.txt [--baseline base2.txt ...] \
        --patched  pat1.txt  [--patched  pat2.txt  ...] \
        [--spec my_opt.yaml] [--json score.json] [--output score.md]

    # crivo2 report-dir layout (baseline/ and patched/ subdirs with perf_stat.txt)
    frontend_tiered_score.py --report-dir /tmp/crivo2-report

Exit code is 0 on ACCEPT/NEUTRAL, 2 on REJECT (so a CI gate can branch on it).
Stdlib only — safe to run on any CI runner.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from statistics import mean, pstdev

# ── Metric registry ──────────────────────────────────────────────────────────
# Each metric maps to one or more acceptable perf counter names (aliases across
# uarchs / perf versions). The first alias found in the parsed data is used.

IPC_INSTR_ALIASES = ["instructions", "INST_RETIRED.ANY", "inst_retired.any"]
IPC_CYCLE_ALIASES = ["cycles", "cpu-cycles", "CPU_CLK_UNHALTED.THREAD",
                     "cpu_clk_unhalted.thread", "cpu_clk_unhalted.thread_p"]

# MPKI numerator aliases (denominator is always instructions)
MPKI_ALIASES = {
    "L1i MPKI":        ["L1-icache-load-misses", "ICACHE_64B.IFTAG_MISS",
                        "icache_64b.iftag_miss", "ICACHE_16B.IFDATA_STALL"],
    "L1-iTLB MPKI":    ["iTLB-load-misses", "ITLB_MISSES.WALK_COMPLETED",
                        "itlb_misses.walk_completed", "ITLB_MISSES.MISS_CAUSES_A_WALK"],
    "Branch MPKI":     ["branch-misses", "branch-load-misses",
                        "BR_MISP_RETIRED.ALL_BRANCHES", "br_misp_retired.all_branches"],
    "L2i MPKI":        ["l2_rqsts.code_rd_miss", "L2_RQSTS.CODE_RD_MISS", "r2424"],
    "LLC-load MPKI":   ["LLC-load-misses", "LONGEST_LAT_CACHE.MISS",
                        "longest_lat_cache.miss", "offcore_response.demand_code_rd.l3_miss"],
    "BTB MPKI":        ["baclears.any", "BACLEARS.ANY", "re601", "r01e6"],
}

# Tier membership and default weights. T0 carries the most weight (IPC is king
# for frontend apps); T1 next; T2 least.
TIERS = {
    "T0": {"weight": 0.70, "metrics": ["IPC"]},
    "T1": {"weight": 0.20, "metrics": ["L1i MPKI", "L1-iTLB MPKI", "Branch MPKI"]},
    "T2": {"weight": 0.10, "metrics": ["L2i MPKI", "LLC-load MPKI", "BTB MPKI"]},
}

# "higher is better" metrics; everything else (the MPKIs) is "lower is better".
HIGHER_IS_BETTER = {"IPC"}

# Verdict tuning (percent units, on improvement_pct).
DEFAULTS = {
    "noise_band_pct": 1.0,     # |improvement| <= band  -> treated as noise
    "ipc_accept_pct": 0.30,    # IPC improvement >= this -> eligible to ACCEPT
    "ipc_reject_pct": 0.75,    # IPC regression  >= this -> force REJECT
    "score_accept": 0.25,      # weighted score >= this  -> ACCEPT
    "score_reject": -0.50,     # weighted score <= this  -> REJECT
    "clamp_pct": 100.0,        # clamp per-metric improvement to +/- this
    "noise_k": 2.0,            # noise band = max(noise_band_pct, k * rel_stdev%)
}


# ── perf stat parsing ────────────────────────────────────────────────────────

def _parse_run(text: str) -> dict[str, float]:
    """Parse ONE perf-stat text blob into {counter_name: value}.

    A counter may appear several times in a single run because `perf stat -M tma_*`
    multiplexes metric groups and re-prints shared events. Those repeats are NOT
    independent samples — they are averaged into one value per counter per run.
    (Treating them as samples is exactly the bug that manufactured false
    significance in the old report; we deliberately collapse them here.)
    """
    raw: dict[str, list[float]] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("Performance") or s.startswith("<"):
            continue
        # raw counter / event:  "5,334,550,374,764      cycles ..."
        m = re.match(r"^([\d,]+(?:\.\d+)?)\s+([A-Za-z0-9._:\-]+)", s)
        if not m:
            continue
        val = float(m.group(1).replace(",", ""))
        name = m.group(2).rstrip(":").replace(":u", "").replace(":k", "")
        raw.setdefault(name, []).append(val)
    return {k: mean(v) for k, v in raw.items()}


def parse_variant(paths: list[str]) -> list[dict[str, float]]:
    """Parse each file as one trial -> list of per-run counter dicts."""
    runs: list[dict[str, float]] = []
    for p in paths:
        try:
            txt = open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        run = _parse_run(txt)
        if run:
            runs.append(run)
    return runs


def _lookup(run: dict[str, float], aliases: list[str]) -> float | None:
    # case-insensitive alias match
    lower = {k.lower(): val for k, val in run.items()}
    for a in aliases:
        if a in run:
            return run[a]
        if a.lower() in lower:
            return lower[a.lower()]
    return None


def metrics_for_run(run: dict[str, float]) -> dict[str, float]:
    """Derive IPC + all MPKIs for a single run (missing counters -> absent)."""
    out: dict[str, float] = {}
    instr = _lookup(run, IPC_INSTR_ALIASES)
    cyc = _lookup(run, IPC_CYCLE_ALIASES)
    if instr and cyc and cyc > 0:
        out["IPC"] = instr / cyc
    if instr and instr > 0:
        for metric, aliases in MPKI_ALIASES.items():
            num = _lookup(run, aliases)
            if num is not None:
                out[metric] = num / instr * 1000.0
    return out


# ── Scoring ──────────────────────────────────────────────────────────────────

@dataclass
class MetricResult:
    metric: str
    tier: str
    baseline: float
    patched: float
    unit: str
    improvement_pct: float          # sign-normalized: + == patched better
    noise_band_pct: float
    significant: bool
    direction: str                  # "better" | "worse" | "noise" | "n/a"


@dataclass
class Score:
    spec: str
    weighted_score: float
    verdict: str
    reason: str
    tier_scores: dict[str, float] = field(default_factory=dict)
    tier_weights: dict[str, float] = field(default_factory=dict)
    metrics: list[dict] = field(default_factory=list)
    ipc_improvement_pct: float = 0.0
    n_baseline_trials: int = 0
    n_patched_trials: int = 0
    missing_metrics: list[str] = field(default_factory=list)


def _agg(runs: list[dict[str, float]], metric: str) -> tuple[float | None, float]:
    """Return (mean, rel_stdev_pct) of `metric` across runs."""
    vals = [m[metric] for r in runs for m in [metrics_for_run(r)] if metric in m]
    if not vals:
        return None, 0.0
    mu = mean(vals)
    rel = (pstdev(vals) / abs(mu) * 100.0) if len(vals) > 1 and mu else 0.0
    return mu, rel


def compute_score(baseline_runs: list[dict[str, float]],
                  patched_runs: list[dict[str, float]],
                  spec: str = "unknown",
                  weights: dict[str, float] | None = None,
                  cfg: dict | None = None) -> Score:
    cfg = {**DEFAULTS, **(cfg or {})}
    tier_w = {t: (weights.get(t) if weights and t in weights else TIERS[t]["weight"])
              for t in TIERS}

    results: list[MetricResult] = []
    missing: list[str] = []

    for tier, spec_t in TIERS.items():
        for metric in spec_t["metrics"]:
            b_mu, b_rel = _agg(baseline_runs, metric)
            p_mu, p_rel = _agg(patched_runs, metric)
            if b_mu is None or p_mu is None or b_mu == 0:
                missing.append(metric)
                continue
            higher_better = metric in HIGHER_IS_BETTER
            if higher_better:
                imp = (p_mu - b_mu) / abs(b_mu) * 100.0
            else:
                imp = (b_mu - p_mu) / abs(b_mu) * 100.0
            imp = max(-cfg["clamp_pct"], min(cfg["clamp_pct"], imp))
            band = max(cfg["noise_band_pct"], cfg["noise_k"] * max(b_rel, p_rel))
            sig = abs(imp) > band
            direction = "better" if (sig and imp > 0) else \
                        "worse" if (sig and imp < 0) else "noise"
            results.append(MetricResult(
                metric=metric, tier=tier, baseline=b_mu, patched=p_mu,
                unit=("IPC" if metric == "IPC" else "MPKI"),
                improvement_pct=imp, noise_band_pct=band,
                significant=sig, direction=direction))

    # tier sub-scores = equal-weighted mean of member improvements present
    tier_scores: dict[str, float] = {}
    for tier in TIERS:
        members = [r.improvement_pct for r in results if r.tier == tier]
        if members:
            tier_scores[tier] = mean(members)

    # renormalize tier weights over tiers that actually have data
    present = {t: tier_w[t] for t in tier_scores}
    wsum = sum(present.values()) or 1.0
    norm_w = {t: w / wsum for t, w in present.items()}
    weighted = sum(tier_scores[t] * norm_w[t] for t in tier_scores)

    ipc_imp = next((r.improvement_pct for r in results if r.metric == "IPC"), 0.0)
    ipc_present = any(r.metric == "IPC" for r in results)

    verdict, reason = _decide(weighted, ipc_imp, ipc_present, results, cfg)

    return Score(
        spec=spec,
        weighted_score=round(weighted, 4),
        verdict=verdict,
        reason=reason,
        tier_scores={t: round(v, 4) for t, v in tier_scores.items()},
        tier_weights={t: round(norm_w.get(t, 0.0), 4) for t in TIERS},
        metrics=[asdict(r) for r in results],
        ipc_improvement_pct=round(ipc_imp, 4),
        n_baseline_trials=len(baseline_runs),
        n_patched_trials=len(patched_runs),
        missing_metrics=missing,
    )


def _decide(score: float, ipc_imp: float, ipc_present: bool,
            results: list[MetricResult], cfg: dict) -> tuple[str, str]:
    """Frontend policy: IPC (T0) is authoritative, then the weighted score,
    with a noise band that prevents rejecting on measurement jitter."""
    if not ipc_present:
        return ("NEUTRAL",
                "IPC (T0) could not be computed — insufficient counters to judge a "
                "frontend optimization; not rejecting on lower tiers alone.")
    # 1) IPC is king: a clear IPC regression forces REJECT.
    if ipc_imp <= -cfg["ipc_reject_pct"]:
        return ("REJECT",
                f"IPC regressed {ipc_imp:+.2f}% (beyond -{cfg['ipc_reject_pct']:.2f}% "
                f"T0 tolerance); weighted frontend score {score:+.3f}.")
    # 2) Strong, score-confirmed improvement.
    if ipc_imp >= cfg["ipc_accept_pct"] and score >= cfg["score_accept"]:
        return ("ACCEPT",
                f"IPC improved {ipc_imp:+.2f}% with weighted frontend score "
                f"{score:+.3f} (>= {cfg['score_accept']}).")
    # 3) Weighted score clearly negative even without an IPC-killer.
    if score <= cfg["score_reject"]:
        return ("REJECT",
                f"Weighted frontend score {score:+.3f} <= {cfg['score_reject']} "
                f"(IPC {ipc_imp:+.2f}%); lower-tier frontend metrics regressed.")
    # 4) Everything else is within noise / mixed -> do NOT reject on jitter.
    return ("NEUTRAL",
            f"Change is within the noise band (IPC {ipc_imp:+.2f}%, weighted score "
            f"{score:+.3f}); no significant frontend regression or improvement.")


# ── Reporting ────────────────────────────────────────────────────────────────

def render_markdown(s: Score) -> str:
    emoji = {"ACCEPT": "✅", "NEUTRAL": "➖", "REJECT": "❌"}.get(s.verdict, "")
    L = []
    L.append(f"## 🎯 Frontend Tiered Score — verdict: {emoji} **{s.verdict}**")
    L.append("")
    L.append(f"- **Spec**: `{s.spec}`")
    L.append(f"- **Weighted frontend score**: **{s.weighted_score:+.3f}** "
             f"(positive = patched better)")
    L.append(f"- **IPC (T0) improvement**: **{s.ipc_improvement_pct:+.2f}%**")
    L.append(f"- **Trials**: {s.n_baseline_trials} baseline / {s.n_patched_trials} patched")
    L.append(f"- **Reason**: {s.reason}")
    L.append("")
    L.append("### Tier sub-scores")
    L.append("| Tier | Metrics | Weight | Sub-score (mean Δ%) |")
    L.append("|------|---------|-------:|--------------------:|")
    for t in TIERS:
        ms = ", ".join(TIERS[t]["metrics"])
        sub = s.tier_scores.get(t)
        w = s.tier_weights.get(t, 0.0)
        L.append(f"| {t} | {ms} | {w:.2f} | "
                 f"{(f'{sub:+.3f}' if sub is not None else 'n/a')} |")
    L.append("")
    L.append("### Per-metric detail")
    L.append("| Tier | Metric | Baseline | Patched | Improvement | Noise band | Verdict |")
    L.append("|------|--------|---------:|--------:|------------:|-----------:|:-------:|")
    arrow = {"better": "📈 better", "worse": "📉 worse", "noise": "— noise", "n/a": "n/a"}
    for r in s.metrics:
        fb = f"{r['baseline']:.4f}" if r["unit"] == "IPC" else f"{r['baseline']:.3f}"
        fp = f"{r['patched']:.4f}" if r["unit"] == "IPC" else f"{r['patched']:.3f}"
        L.append(f"| {r['tier']} | {r['metric']} | {fb} | {fp} | "
                 f"{r['improvement_pct']:+.2f}% | ±{r['noise_band_pct']:.2f}% | "
                 f"{arrow.get(r['direction'], r['direction'])} |")
    if s.missing_metrics:
        L.append("")
        L.append(f"> ⚠ Missing counters (metric skipped): {', '.join(s.missing_metrics)}. "
                 f"Add the corresponding perf events to capture all tiers "
                 f"(e.g. `baclears.any` for BTB MPKI).")
    return "\n".join(L) + "\n"


# ── File discovery ───────────────────────────────────────────────────────────

def _discover(report_dir: str, variant: str) -> list[str]:
    pats = [os.path.join(report_dir, variant, "*perf_stat*.txt"),
            os.path.join(report_dir, variant, "*.txt"),
            os.path.join(report_dir, f"{variant}*perf_stat*.txt")]
    found: list[str] = []
    for pat in pats:
        found += sorted(glob.glob(pat))
        if found:
            break
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tiered frontend verdict score from perf stat output.")
    ap.add_argument("--baseline", action="append", default=[], help="baseline perf_stat file (repeatable)")
    ap.add_argument("--patched", action="append", default=[], help="patched perf_stat file (repeatable)")
    ap.add_argument("--report-dir", help="dir with baseline/ and patched/ subdirs of perf_stat txt")
    ap.add_argument("--spec", default="unknown", help="optimization spec name/id")
    ap.add_argument("--weights", help="override tier weights as 'T0,T1,T2', e.g. '0.7,0.2,0.1'")
    ap.add_argument("--json", help="write machine-readable score JSON here")
    ap.add_argument("--output", help="write markdown report here")
    args = ap.parse_args(argv)

    base_files, patch_files = list(args.baseline), list(args.patched)
    if args.report_dir:
        base_files += _discover(args.report_dir, "baseline")
        patch_files += _discover(args.report_dir, "patched")

    if not base_files or not patch_files:
        ap.error("need at least one baseline and one patched perf_stat file "
                 "(via --baseline/--patched or --report-dir)")

    weights = None
    if args.weights:
        try:
            w0, w1, w2 = (float(x) for x in args.weights.split(","))
            weights = {"T0": w0, "T1": w1, "T2": w2}
        except ValueError:
            ap.error("--weights must be three comma-separated numbers, e.g. '0.7,0.2,0.1'")

    baseline_runs = parse_variant(base_files)
    patched_runs = parse_variant(patch_files)
    if not baseline_runs or not patched_runs:
        ap.error("failed to parse any counters from the provided perf_stat files")

    score = compute_score(baseline_runs, patched_runs, spec=args.spec, weights=weights)

    payload = asdict(score)
    if args.json:
        json.dump(payload, open(args.json, "w"), indent=2)
    md = render_markdown(score)
    if args.output:
        open(args.output, "w").write(md)

    # stdout: human report + machine JSON block (easy for the orchestrator to read)
    print(md)
    print("```json")
    print(json.dumps(payload, indent=2))
    print("```")

    return 2 if score.verdict == "REJECT" else 0


if __name__ == "__main__":
    sys.exit(main())
