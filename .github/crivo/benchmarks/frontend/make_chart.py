#!/usr/bin/env python3
"""Render the TMA L1 stacked bar chart + metrics.csv for the four frontend
Kubernetes benchmarks. Reads results/<app>.json, writes results/tma_breakdown.png
and results/metrics.csv.
"""
import json, csv, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, "results")
order = ["scheduler_perf", "apiserver", "kube-burner", "clusterloader2"]
xlabels = ["scheduler_perf\n(BenchmarkPerfScheduling)",
           "apiserver\n(BenchmarkFieldValidation)",
           "kube-burner\n(apiserver under load)",
           "clusterloader2\n(apiserver under load)"]

rows = {}
for app in order:
    with open(os.path.join(RES, f"{app}.json")) as f:
        rows[app] = json.loads(f.read().strip().splitlines()[-1])

cols = ["IPC", "L1 D-cache MPKI", "L1 I-cache MPKI", "LLC MPKI", "Branch Predictor MPKI",
        "BTB MPKI", "L1 D-TLB MPKI", "L1 I-TLB MPKI", "L2 TLB MPKI", "CPU Utilization %",
        "Memory BW Total (GB/s)", "Frontend Bound %", "Backend Bound %", "Retiring %", "Bad Speculation %"]

with open(os.path.join(RES, "metrics.csv"), "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["Metric"] + order)
    for c in cols:
        w.writerow([c] + [f"{rows[a][c]:.3f}" for a in order])

comp = ["Retiring %", "Bad Speculation %", "Frontend Bound %", "Backend Bound %"]
labels = ["Retiring", "Bad Speculation", "Frontend Bound", "Backend Bound"]
colors = ["#2ca02c", "#d62728", "#ff7f0e", "#1f77b4"]

x = np.arange(len(order))
totals = {a: sum(rows[a][k] for k in comp) for a in order}
bottom = np.zeros(len(order))
fig, ax = plt.subplots(figsize=(10, 6))
for key, lab, col in zip(comp, labels, colors):
    vals = np.array([rows[a][key] / totals[a] * 100 for a in order])
    ax.bar(x, vals, bottom=bottom, label=lab, color=col, edgecolor="white", width=0.62)
    for xi, v, b in zip(x, vals, bottom):
        if v >= 3:
            ax.text(xi, b + v / 2, f"{v:.1f}", ha="center", va="center",
                    color="white", fontsize=9, fontweight="bold")
    bottom += vals

ax.set_ylabel("Pipeline Slots (%)", fontsize=12)
ax.set_title("Top-Down Microarchitecture Analysis (TMA Level-1) — frontend-bound Kubernetes Go benchmarks\n"
             "Xeon Gold 6140 (Skylake-SP), perf 6.8.12", fontsize=12)
ax.set_xticks(x)
ax.set_xticklabels(xlabels, fontsize=9)
ax.set_ylim(0, 105)
ax.axhline(100, color="gray", ls="--", lw=0.8, alpha=0.6)
for xi, a in zip(x, order):
    ax.text(xi, 101.5, f"IPC {rows[a]['IPC']:.2f}", ha="center", va="bottom", fontsize=9)
ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.10), ncol=4, frameon=False)
ax.grid(axis="y", alpha=0.25)
plt.tight_layout()
out = os.path.join(RES, "tma_breakdown.png")
plt.savefig(out, dpi=150, bbox_inches="tight")
print("wrote", out)
print("wrote", os.path.join(RES, "metrics.csv"))
