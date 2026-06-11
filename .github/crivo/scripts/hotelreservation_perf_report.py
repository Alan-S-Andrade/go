#!/usr/bin/env python3
"""Crivo HotelReservation Performance Report Generator.

Reads benchmark data from hotelreservation_benchmark.sh output and produces:
  - Perf counter comparison (baseline vs patched) with Welch's t-test
  - Binary size comparison per microservice
  - Compilation statistics delta (escape analysis, inlining, BCE)
  - wrk2 latency comparison
  - ASCII charts for GitHub-compatible rendering
  - Full JSON artifact for downstream consumption

Usage:
    python3 scripts/hotelreservation_perf_report.py <benchmark_output_dir> [--output report.md]
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] HR-REPORT: {msg}", file=sys.stderr)


# ── Data models ──────────────────────────────────────────────────────


@dataclass
class PerfCounter:
    name: str
    baseline_mean: float
    baseline_stddev: float
    patched_mean: float
    patched_stddev: float
    n_baseline: int = 5
    n_patched: int = 5

    @property
    def delta(self) -> float:
        return self.patched_mean - self.baseline_mean

    @property
    def delta_pct(self) -> float:
        if self.baseline_mean == 0:
            return 0.0
        return (self.delta / self.baseline_mean) * 100

    @property
    def improved(self) -> bool:
        # For most counters, lower is better (misses, faults, time)
        # For IPC and tma_retiring, higher is better
        name_lower = self.name.lower()
        if "ipc" in name_lower or name_lower == "instructions" or "retiring" in name_lower:
            return self.patched_mean > self.baseline_mean
        return self.patched_mean < self.baseline_mean


@dataclass
class BinarySize:
    service: str
    baseline: int
    patched: int

    @property
    def delta(self) -> int:
        return self.patched - self.baseline

    @property
    def delta_pct(self) -> float:
        if self.baseline == 0:
            return 0.0
        return (self.delta / self.baseline) * 100


# ── Statistics ───────────────────────────────────────────────────────


def welch_t_test(
    mean1: float, std1: float, n1: int,
    mean2: float, std2: float, n2: int,
) -> dict:
    """Welch's t-test for unequal variances."""
    if std1 == 0 and std2 == 0:
        return {"t_stat": 0.0, "df": n1 + n2 - 2, "p_value": 1.0, "significant": False}

    se1 = (std1 ** 2) / n1 if n1 > 0 else 0
    se2 = (std2 ** 2) / n2 if n2 > 0 else 0
    se_diff = math.sqrt(se1 + se2)

    if se_diff == 0:
        return {"t_stat": 0.0, "df": n1 + n2 - 2, "p_value": 1.0, "significant": False}

    t_stat = (mean1 - mean2) / se_diff

    # Welch-Satterthwaite degrees of freedom
    num = (se1 + se2) ** 2
    d1 = (se1 ** 2) / (n1 - 1) if n1 > 1 else 0
    d2 = (se2 ** 2) / (n2 - 1) if n2 > 1 else 0
    den = d1 + d2
    df = num / den if den > 0 else n1 + n2 - 2

    # Approximate p-value using normal approximation
    z = abs(t_stat)
    if z > 6:
        p_value = 0.0001
    elif z > 3.29:
        p_value = 0.001
    elif z > 2.576:
        p_value = 0.01
    elif z > 1.96:
        p_value = 0.05
    elif z > 1.645:
        p_value = 0.10
    else:
        b0 = 0.2316419
        b1, b2, b3 = 0.319381530, -0.356563782, 1.781477937
        b4, b5 = -1.821255978, 1.330274429
        t_val = 1.0 / (1.0 + b0 * z)
        phi = (1.0 / math.sqrt(2 * math.pi)) * math.exp(-z * z / 2)
        cdf = 1.0 - phi * (b1 * t_val + b2 * t_val**2 + b3 * t_val**3 + b4 * t_val**4 + b5 * t_val**5)
        p_value = round(2 * (1 - cdf), 6)

    return {
        "t_stat": round(t_stat, 4),
        "df": round(df, 2),
        "p_value": p_value,
        "significant": p_value < 0.05,
    }


def cohens_d(mean1: float, std1: float, mean2: float, std2: float) -> float:
    pooled = math.sqrt((std1**2 + std2**2) / 2) if (std1 > 0 or std2 > 0) else 1
    return (mean2 - mean1) / pooled if pooled > 0 else 0


def effect_label(d: float) -> str:
    ad = abs(d)
    if ad > 0.8:
        return "large"
    if ad > 0.5:
        return "medium"
    if ad > 0.2:
        return "small"
    return "negligible"


# ── Parsers ──────────────────────────────────────────────────────────


def parse_perf_stat_text(path: Path) -> dict[str, list[float]]:
    """Parse perf stat text output into counter -> list of values.
    
    Handles both raw events (cycles, instructions, ...) and TMA metrics
    output by `perf stat -M tma_*` which appear as percentage lines like:
        45.2%  tma_backend_bound
    """
    counters: dict[str, list[float]] = {}
    if not path.exists():
        return counters

    text = path.read_text()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("Performance"):
            continue

        # TMA metric format: "  45.2 %  tma_backend_bound" or similar
        m_tma = re.match(r"^\s*([\d,.]+)\s*%?\s+(tma_\w+)", line)
        if m_tma:
            val_str = m_tma.group(1).replace(",", "")
            name = m_tma.group(2)
            try:
                val = float(val_str)
                counters.setdefault(name, []).append(val)
            except ValueError:
                pass
            continue

        # Standard counter format: "  1,234,567      cycles"
        m = re.match(r"^\s*([\d,\.]+)\s+(\S+)", line)
        if m:
            val_str = m.group(1).replace(",", "")
            name = m.group(2).rstrip(":u").rstrip(":k")
            try:
                val = float(val_str)
                counters.setdefault(name, []).append(val)
            except ValueError:
                pass

    return counters


def parse_perf_stat_json(path: Path) -> dict[str, list[float]]:
    """Parse perf stat JSON output (one JSON object per line).
    
    Handles both raw event counters and TMA metric-group entries which
    use the "metric-value" / "metric-unit" keys.
    """
    counters: dict[str, list[float]] = {}
    if not path.exists():
        return counters

    text = path.read_text()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)

            # TMA metric group entry: {"metric-value": "45.23", "metric-unit": "tma_backend_bound"}
            metric_unit = obj.get("metric-unit", "")
            metric_val = obj.get("metric-value", "")
            if metric_unit and metric_val:
                try:
                    val = float(str(metric_val).replace(",", ""))
                    counters.setdefault(metric_unit, []).append(val)
                except ValueError:
                    pass

            # Raw event entry: {"event": "cycles", "counter-value": "123456789"}
            name = obj.get("event", "")
            val = obj.get("counter-value", 0)
            if isinstance(val, str):
                val = float(val.replace(",", "")) if val else 0
            if name and val:
                counters.setdefault(name, []).append(float(val))
        except (json.JSONDecodeError, ValueError):
            pass

    return counters


def parse_wrk2_output(path: Path) -> dict:
    """Parse wrk2 output for latency stats."""
    result = {}
    if not path.exists():
        return result

    text = path.read_text()

    # Requests/sec
    m = re.search(r"Requests/sec:\s+([\d.]+)", text)
    if m:
        result["rps"] = float(m.group(1))

    # Latency
    m = re.search(r"Latency\s+([\d.]+\w+)\s+([\d.]+\w+)\s+([\d.]+\w+)", text)
    if m:
        result["latency_avg"] = m.group(1)
        result["latency_stdev"] = m.group(2)
        result["latency_max"] = m.group(3)

    # Percentiles
    for pct in ["50.000%", "75.000%", "90.000%", "99.000%", "99.900%", "99.990%"]:
        m = re.search(rf"{re.escape(pct)}\s+([\d.]+\w+)", text)
        if m:
            result[f"p{pct.split('.')[0]}"] = m.group(1)

    # Errors
    m = re.search(r"Non-2xx or 3xx responses:\s+(\d+)", text)
    if m:
        result["errors"] = int(m.group(1))

    return result


# ── Report Generator ─────────────────────────────────────────────────


def fmt_num(v: float) -> str:
    if v > 1_000_000_000:
        return f"{v / 1e9:.2f}B"
    if v > 1_000_000:
        return f"{v / 1e6:.2f}M"
    if v > 1_000:
        return f"{v / 1e3:.1f}K"
    return f"{v:.1f}"


def generate_report(data_dir: Path) -> tuple[str, dict]:
    """Generate the full markdown report and JSON artifact."""
    lines: list[str] = []
    artifact: dict = {}

    # Load metadata
    meta_path = data_dir / "metadata.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}

    lines.append("# 📊 Crivo HotelReservation Performance Report")
    lines.append("")
    lines.append(f"**Generated**: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
    lines.append(f"**Stock Go**: `{meta.get('stock_go', 'unknown')}`")
    lines.append(f"**Patched Go**: `{meta.get('patched_go', 'unknown')}`")
    lines.append(f"**DeathStarBench**: `{meta.get('dsb_version', 'unknown')}`")
    lines.append(f"**CPU**: {meta.get('cpu_model', 'unknown')} ({meta.get('cpu_count', '?')} cores)")
    lines.append(f"**Kernel**: {meta.get('kernel', 'unknown')}")
    lines.append(f"**wrk2 config**: {meta.get('wrk2_rps', '?')} RPS, "
                 f"{meta.get('wrk2_threads', '?')}T/{meta.get('wrk2_connections', '?')}C, "
                 f"{meta.get('wrk2_duration', '?')}")
    lines.append("")

    # ── Build Time ───────────────────────────────────────────────────
    lines.append("## ⏱️ Build Time Comparison")
    lines.append("")
    b_time = float((data_dir / "baseline" / "build_time.txt").read_text().strip()) if (data_dir / "baseline" / "build_time.txt").exists() else 0
    p_time = float((data_dir / "patched" / "build_time.txt").read_text().strip()) if (data_dir / "patched" / "build_time.txt").exists() else 0
    delta_time = p_time - b_time
    delta_pct = (delta_time / b_time * 100) if b_time > 0 else 0
    lines.append(f"| Variant | Time (s) |")
    lines.append(f"|---------|----------|")
    lines.append(f"| Baseline (stock) | {b_time:.3f} |")
    lines.append(f"| Patched | {p_time:.3f} |")
    lines.append(f"| **Delta** | **{delta_time:+.3f}s ({delta_pct:+.1f}%)** |")
    lines.append("")

    artifact["build_time"] = {"baseline": b_time, "patched": p_time, "delta_s": delta_time, "delta_pct": delta_pct}

    # ── Binary Sizes ─────────────────────────────────────────────────
    lines.append("## 📦 Binary Size Comparison")
    lines.append("")
    lines.append("| Service | Baseline | Patched | Δ | Δ% |")
    lines.append("|---------|----------|---------|---|-----|")

    b_sizes = json.loads((data_dir / "baseline" / "binary_sizes.json").read_text()) if (data_dir / "baseline" / "binary_sizes.json").exists() else {}
    p_sizes = json.loads((data_dir / "patched" / "binary_sizes.json").read_text()) if (data_dir / "patched" / "binary_sizes.json").exists() else {}

    size_data = []
    for svc in sorted(set(list(b_sizes.keys()) + list(p_sizes.keys()))):
        bv = b_sizes.get(svc, 0)
        pv = p_sizes.get(svc, 0)
        d = pv - bv
        dp = (d / bv * 100) if bv > 0 else 0
        lines.append(f"| {svc} | {fmt_num(bv)} | {fmt_num(pv)} | {fmt_num(d)} | {dp:+.2f}% |")
        size_data.append({"service": svc, "baseline": bv, "patched": pv, "delta": d, "delta_pct": round(dp, 2)})

    lines.append("")
    artifact["binary_sizes"] = size_data

    # ── Perf Counters ────────────────────────────────────────────────
    lines.append("## 🔬 Microarchitectural Performance Counters")
    lines.append("")

    b_perf = parse_perf_stat_text(data_dir / "baseline" / "perf_stat.txt")
    p_perf = parse_perf_stat_text(data_dir / "patched" / "perf_stat.txt")

    # Fall back to JSON if text parsing yields nothing
    if not b_perf:
        b_perf = parse_perf_stat_json(data_dir / "baseline" / "perf_stat.json")
    if not p_perf:
        p_perf = parse_perf_stat_json(data_dir / "patched" / "perf_stat.json")

    shared_counters = sorted(set(b_perf.keys()) & set(p_perf.keys()))

    if shared_counters:
        lines.append("| Counter | Baseline (mean±σ) | Patched (mean±σ) | Δ | Δ% | p-value | Sig? | Effect |")
        lines.append("|---------|-------------------|------------------|---|-----|---------|------|--------|")

        perf_data = []
        for counter in shared_counters:
            b_vals = b_perf[counter]
            p_vals = p_perf[counter]

            b_mean = sum(b_vals) / len(b_vals)
            b_std = math.sqrt(sum((x - b_mean) ** 2 for x in b_vals) / (len(b_vals) - 1)) if len(b_vals) > 1 else 0
            p_mean = sum(p_vals) / len(p_vals)
            p_std = math.sqrt(sum((x - p_mean) ** 2 for x in p_vals) / (len(p_vals) - 1)) if len(p_vals) > 1 else 0

            delta = p_mean - b_mean
            delta_pct = (delta / b_mean * 100) if b_mean > 0 else 0

            test = welch_t_test(b_mean, b_std, len(b_vals), p_mean, p_std, len(p_vals))
            cd = cohens_d(b_mean, b_std, p_mean, p_std)
            el = effect_label(cd)

            sig = "✅" if test["significant"] else "—"
            direction = "📉" if delta < 0 else "📈" if delta > 0 else "—"

            lines.append(
                f"| {counter} | {fmt_num(b_mean)}±{fmt_num(b_std)} | "
                f"{fmt_num(p_mean)}±{fmt_num(p_std)} | "
                f"{fmt_num(delta)} | {delta_pct:+.2f}% | "
                f"{test['p_value']:.4f} | {sig} | {el} {direction} |"
            )

            perf_data.append({
                "counter": counter,
                "baseline_mean": round(b_mean, 2),
                "baseline_stddev": round(b_std, 2),
                "patched_mean": round(p_mean, 2),
                "patched_stddev": round(p_std, 2),
                "delta": round(delta, 2),
                "delta_pct": round(delta_pct, 4),
                "p_value": test["p_value"],
                "significant": test["significant"],
                "cohens_d": round(cd, 4),
                "effect_size": el,
            })

        lines.append("")
        lines.append(f"*n={len(b_perf[shared_counters[0]])} samples. Welch's t-test, α=0.05.*")
        lines.append("")

        # Derived metrics
        b_cycles = b_perf.get("cycles", [0])
        b_instr = b_perf.get("instructions", [0])
        p_cycles = p_perf.get("cycles", [0])
        p_instr = p_perf.get("instructions", [0])

        b_ipc = (sum(b_instr) / len(b_instr)) / (sum(b_cycles) / len(b_cycles)) if sum(b_cycles) > 0 else 0
        p_ipc = (sum(p_instr) / len(p_instr)) / (sum(p_cycles) / len(p_cycles)) if sum(p_cycles) > 0 else 0

        lines.append("### Derived Metrics")
        lines.append("")
        lines.append(f"- **IPC**: {b_ipc:.4f} → {p_ipc:.4f} ({p_ipc - b_ipc:+.4f})")

        # L1-dcache miss rate (L1-dcache-load-misses / L1-dcache-loads)
        b_dcl = b_perf.get("L1-dcache-loads", [0])
        b_dclm = b_perf.get("L1-dcache-load-misses", [0])
        p_dcl = p_perf.get("L1-dcache-loads", [0])
        p_dclm = p_perf.get("L1-dcache-load-misses", [0])
        b_dcmr = (sum(b_dclm) / len(b_dclm)) / (sum(b_dcl) / len(b_dcl)) * 100 if sum(b_dcl) > 0 else 0
        p_dcmr = (sum(p_dclm) / len(p_dclm)) / (sum(p_dcl) / len(p_dcl)) * 100 if sum(p_dcl) > 0 else 0
        lines.append(f"- **L1-D cache miss rate**: {b_dcmr:.4f}% → {p_dcmr:.4f}% ({p_dcmr - b_dcmr:+.4f}%)")

        # Branch miss rate (branch-misses / branch-load-misses is a raw event;
        # branch-misses standalone gives misprediction count)
        b_bm = b_perf.get("branch-misses", [0])
        p_bm = p_perf.get("branch-misses", [0])
        b_bm_mean = sum(b_bm) / len(b_bm)
        p_bm_mean = sum(p_bm) / len(p_bm)
        bm_delta = p_bm_mean - b_bm_mean
        bm_pct = (bm_delta / b_bm_mean * 100) if b_bm_mean > 0 else 0
        lines.append(f"- **Branch misses**: {fmt_num(b_bm_mean)} → {fmt_num(p_bm_mean)} ({bm_pct:+.2f}%)")

        # TMA top-level breakdown (if captured as metric values)
        lines.append("")
        lines.append("### TMA Top-Level Breakdown")
        lines.append("")
        tma_metrics = ["tma_backend_bound", "tma_bad_speculation", "tma_frontend_bound", "tma_retiring"]
        has_tma = False
        for tma in tma_metrics:
            b_tma = b_perf.get(tma, [])
            p_tma = p_perf.get(tma, [])
            if b_tma and p_tma:
                has_tma = True
                b_val = sum(b_tma) / len(b_tma)
                p_val = sum(p_tma) / len(p_tma)
                delta_val = p_val - b_val
                label = tma.replace("tma_", "").replace("_", " ").title()
                lines.append(f"- **{label}**: {b_val:.2f}% → {p_val:.2f}% ({delta_val:+.2f}%)")
        if not has_tma:
            lines.append("*TMA metrics not available in perf output (requires `-M` support).*")
        lines.append("")

        # ASCII delta chart
        lines.append("### Performance Delta Chart")
        lines.append("")
        lines.append("```")
        for pd in perf_data:
            pct = pd["delta_pct"]
            bar_len = min(int(abs(pct) * 2), 40)
            bar = "█" * bar_len if bar_len > 0 else "▏"
            direction = "◀" if pct < 0 else "▶" if pct > 0 else "="
            sig_mark = "*" if pd["significant"] else " "
            name = pd["counter"][:22].ljust(22)
            lines.append(f"{name} {direction} {bar} {pct:+.2f}% {sig_mark}")
        lines.append("```")
        lines.append("*◀ = improvement (lower), ▶ = regression (higher), * = p<0.05*")
        lines.append("")

        artifact["perf_counters"] = perf_data
    else:
        lines.append("*No perf counter data available (perf may not be installed or accessible).*")
        lines.append("")

    # ── wrk2 Latency ─────────────────────────────────────────────────
    lines.append("## 🌐 wrk2 Latency Comparison")
    lines.append("")

    b_wrk = parse_wrk2_output(data_dir / "baseline" / "wrk2_output.txt")
    p_wrk = parse_wrk2_output(data_dir / "patched" / "wrk2_output.txt")

    if b_wrk or p_wrk:
        lines.append("| Metric | Baseline | Patched |")
        lines.append("|--------|----------|---------|")
        for key in ["rps", "latency_avg", "latency_stdev", "latency_max", "p50", "p75", "p90", "p99", "errors"]:
            bv = b_wrk.get(key, "—")
            pv = p_wrk.get(key, "—")
            lines.append(f"| {key} | {bv} | {pv} |")
        lines.append("")
        artifact["wrk2"] = {"baseline": b_wrk, "patched": p_wrk}
    else:
        lines.append("*No wrk2 data available.*")
        lines.append("")

    # ── Compilation Stats ────────────────────────────────────────────
    lines.append("## 🏗️ Compilation Statistics Delta")
    lines.append("")

    comp_stats = {}
    for label, logfile in [
        ("Escape analysis (heap escapes)", "escape_analysis.log"),
        ("Inlining decisions", "inlining.log"),
        ("BCE eliminations", "bce_debug.log"),
        ("SSA prove facts", "ssa_prove.log"),
    ]:
        b_path = data_dir / "baseline" / logfile
        p_path = data_dir / "patched" / logfile

        b_count = 0
        p_count = 0

        if b_path.exists():
            b_text = b_path.read_text()
            if "escape" in logfile:
                b_count = b_text.count("escapes to heap")
            elif "inlining" in logfile:
                b_count = b_text.count("can inline") + b_text.count("inlining call")
            elif "bce" in logfile:
                b_count = len(b_text.splitlines())
            elif "prove" in logfile:
                b_count = b_text.count("Proved")

        if p_path.exists():
            p_text = p_path.read_text()
            if "escape" in logfile:
                p_count = p_text.count("escapes to heap")
            elif "inlining" in logfile:
                p_count = p_text.count("can inline") + p_text.count("inlining call")
            elif "bce" in logfile:
                p_count = len(p_text.splitlines())
            elif "prove" in logfile:
                p_count = p_text.count("Proved")

        delta = p_count - b_count
        direction = "📉 fewer" if delta < 0 else "📈 more" if delta > 0 else "—"
        lines.append(f"- **{label}**: {b_count:,} → {p_count:,} ({delta:+,} {direction})")
        comp_stats[logfile] = {"baseline": b_count, "patched": p_count, "delta": delta}

    lines.append("")
    artifact["compilation_stats"] = comp_stats

    # ── Verdict ──────────────────────────────────────────────────────
    lines.append("## 🏁 Verdict")
    lines.append("")

    sig_improvements = sum(1 for p in artifact.get("perf_counters", [])
                           if p["significant"] and p["delta"] < 0)
    sig_regressions = sum(1 for p in artifact.get("perf_counters", [])
                          if p["significant"] and p["delta"] > 0)

    if sig_regressions == 0 and sig_improvements > 0:
        verdict = "✅ APPROVED"
        lines.append(f"**{verdict}** — {sig_improvements} significant improvement(s), 0 regressions.")
    elif sig_regressions == 0 and sig_improvements == 0:
        verdict = "🔍 INCONCLUSIVE"
        lines.append(f"**{verdict}** — No statistically significant changes detected.")
    elif sig_improvements > sig_regressions:
        verdict = "⚠️ MIXED"
        lines.append(f"**{verdict}** — {sig_improvements} improvement(s) vs {sig_regressions} regression(s).")
    else:
        verdict = "❌ REJECTED"
        lines.append(f"**{verdict}** — {sig_regressions} significant regression(s) detected.")

    lines.append("")
    artifact["verdict"] = verdict
    artifact["summary"] = {
        "significant_improvements": sig_improvements,
        "significant_regressions": sig_regressions,
        "total_counters": len(artifact.get("perf_counters", [])),
    }
    artifact["metadata"] = meta

    return "\n".join(lines), artifact


# ── Main ─────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="Crivo HotelReservation Performance Report Generator")
    parser.add_argument("data_dir", type=Path, help="Directory with benchmark output")
    parser.add_argument("--output", "-o", type=Path, default=None, help="Output markdown file (default: <data_dir>/report.md)")
    args = parser.parse_args()

    if not args.data_dir.exists():
        log(f"Data directory not found: {args.data_dir}")
        sys.exit(1)

    output_path = args.output or (args.data_dir / "report.md")

    log(f"Reading data from {args.data_dir}")
    report_md, artifact = generate_report(args.data_dir)

    output_path.write_text(report_md)
    log(f"Report written to {output_path}")

    artifact_path = args.data_dir / "report_artifact.json"
    artifact_path.write_text(json.dumps(artifact, indent=2))
    log(f"JSON artifact written to {artifact_path}")

    # Print report to stdout
    print(report_md)


if __name__ == "__main__":
    main()
