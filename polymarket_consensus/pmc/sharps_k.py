"""Sharps (price-quality / CLV ranked) vs profit-ranked bettors at a given agreement level. Exploratory (user question
2026-12-15); uses every game, including already-seen holdout weeks. Run: python -m pmc.sharps_k totals 7"""
import pickle
import sys

import numpy as np

from . import backtest as B
from . import config as C

mt, K = sys.argv[1], int(sys.argv[2])
sh = pickle.load(open(C.OUT_DIR / f"clv_picks_{mt}.pkl", "rb"))
pr = pickle.load(open(C.OUT_DIR / f"allsplits_{mt}.pkl", "rb"))
print(f"\n{mt}: {K}+ agree, positions >= 0.5x their usual bet, opened any time, enter 15 min after the signal")
print(f"  {'who':34} {'M':>4} | {'all games':^26} | train / valid / holdout")
for N in (100, 200):
    for label, src, pk in ((f"sharps (price quality), top {N}", sh, (3, "clv", "all", N)),
                           (f"top {N} by profit, 3 mo", pr, (3, "pnl", "all", N)),
                           (f"top {N} by ROI, 3 mo", pr, (3, "roi", "all", N))):
        for M in (0, 1, 2):
            p = src["picks"].get(pk + (0.5, None, K, M, 15, None), np.array([], dtype=B.PICK_DTYPE))
            test = src["test"]
            if len(p) < 2:
                print(f"  {label:34} <={M:<2} | {len(p):>4} picks"); continue
            s = B.stats(p, test); lo, hi = B.boot_ci(p)
            per = " / ".join(f"{B.stats(p, test, sp).get('picks', 0)}: {100 * B.stats(p, test, sp).get('roi', 0):+.0f}%"
                             for sp in ("train", "valid", "holdout"))
            print(f"  {label:34} <={M:<2} | {s['picks']:>4} picks {100*s['roi']:+6.1f}% [{100*lo:+.0f}, {100*hi:+.0f}] | {per}")
