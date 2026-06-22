#!/usr/bin/env python3
"""Parse perf-stat CSV passes into a single TMA + microarch JSON row.

Reads the per-pass CSV files written by measure_tma.sh inside <dir>:
  tfe.csv / tbe.csv / tbs.csv / trt.csv  -- one TMA L1 component each
  p2a.csv                                -- cache / branch / BTB events
  p2b.csv                                -- TLB walk events
  pbw.csv                                -- uncore IMC CAS counts (memory BW)

Each TMA L1 component is measured in its OWN perf pass so the (many) helper
events for each metric fit within the available GP counters; measuring all
four groups at once on Skylake forces multiplexing that zeroes some groups.

Usage: parse_tma.py <label> <dir> <window_seconds> <util_pct>
Emits one JSON object on stdout.
"""
import sys, csv, json, os

label, d, win, util = sys.argv[1], sys.argv[2], float(sys.argv[3]), float(sys.argv[4])


def load(path):
    vals, metrics = {}, {}
    if not os.path.exists(path):
        return vals, metrics
    with open(path) as f:
        for row in csv.reader(f):
            if not row or row[0].startswith('#'):
                continue
            raw = row[0].strip()
            if raw not in ('', '<not counted>', '<not supported>'):
                try:
                    v = float(raw)
                    ev = row[2].strip() if len(row) > 2 else ''
                    if ev:
                        vals[ev] = vals.get(ev, 0.0) + v
                except ValueError:
                    pass
            # perf -x, prints the metric value in col 5, its name in col 6
            if len(row) >= 7 and row[5].strip():
                toks = row[6].strip().split()
                if toks:
                    try:
                        metrics[toks[-1]] = float(row[5])
                    except ValueError:
                        pass
    return vals, metrics


v1, m_fe = load(f"{d}/tfe.csv")
_,  m_be = load(f"{d}/tbe.csv")
_,  m_bs = load(f"{d}/tbs.csv")
_,  m_rt = load(f"{d}/trt.csv")
m1 = {}
for m in (m_fe, m_be, m_bs, m_rt):
    m1.update(m)
v2a, _ = load(f"{d}/p2a.csv")
v2b, _ = load(f"{d}/p2b.csv")
vbw, _ = load(f"{d}/pbw.csv")


def g(v, *names):
    for n in names:
        if n in v:
            return v[n]
    return 0.0


instr = g(v1, 'instructions') or g(v2a, 'instructions')
cyc = g(v1, 'cpu-cycles', 'cycles')
ipc = instr / cyc if cyc else 0.0
base = g(v2a, 'instructions') or instr


def mpki(x):
    return x / base * 1000 if base else 0.0


l1d = mpki(g(v2a, 'L1D.REPLACEMENT'))
l1i = mpki(g(v2a, 'L1-icache-load-misses', 'ICACHE_64B.IFTAG_MISS'))
llc = mpki(g(v2a, 'LLC-misses'))
brp = mpki(g(v2a, 'branch-misses'))
btb = mpki(g(v2a, 'BACLEARS.ANY'))
ldtlb = mpki(g(v2b, 'DTLB_LOAD_MISSES.MISS_CAUSES_A_WALK') + g(v2b, 'DTLB_STORE_MISSES.MISS_CAUSES_A_WALK'))
litlb = mpki(g(v2b, 'ITLB_MISSES.MISS_CAUSES_A_WALK'))
l2tlb = mpki(g(v2b, 'DTLB_LOAD_MISSES.WALK_COMPLETED') + g(v2b, 'DTLB_STORE_MISSES.WALK_COMPLETED') + g(v2b, 'ITLB_MISSES.WALK_COMPLETED'))

cas = g(vbw, 'unc_m_cas_count.rd') + g(vbw, 'unc_m_cas_count.wr')
bw_gbps = cas * 64.0 / win / 1e9 if win else 0.0

row = {
    'app': label, 'IPC': ipc,
    'L1 D-cache MPKI': l1d, 'L1 I-cache MPKI': l1i, 'LLC MPKI': llc,
    'Branch Predictor MPKI': brp, 'BTB MPKI': btb,
    'L1 D-TLB MPKI': ldtlb, 'L1 I-TLB MPKI': litlb, 'L2 TLB MPKI': l2tlb,
    'CPU Utilization %': util, 'Memory BW Total (GB/s)': bw_gbps,
    'Frontend Bound %': m1.get('tma_frontend_bound', 0.0),
    'Backend Bound %': m1.get('tma_backend_bound', 0.0),
    'Retiring %': m1.get('tma_retiring', 0.0),
    'Bad Speculation %': m1.get('tma_bad_speculation', 0.0),
}
print(json.dumps(row))
