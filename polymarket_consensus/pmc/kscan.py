"""How many must agree? ROI by K (2..20) and M for one fixed broad setting, all games. Exploratory (user question
2026-12-15); includes already-seen holdout games. Run: python -m pmc.kscan totals"""
import sys, numpy as np
from pmc import backtest as B, config as C
from pmc.db import connect
mt = sys.argv[1]
B.G.update(B.load_context(connect(), list(C.LOOKBACK_MONTHS), mt))
test = B.G["test"]
Ks = (2, 3, 5, 7, 10, 15, 20)
pk = (6, "roi", "all", 200)
r = B.run_pooldef((pk, ("train", "valid", "holdout"), (0.5,), (None,), Ks, (0, 1, 2, 5), (15,), (None,)))
print(f"\n{mt}: top 200 bettors (6-month ROI ranking), any open time, enter after 15 min, all {len(test)} games")
print("  K agree | M<=0            | M<=1            | M<=2            | M<=5")
for k in Ks:
    cells = []
    for m in (0, 1, 2, 5):
        p = r.get(pk + (0.5, None, k, m, 15, None), np.array([], dtype=B.PICK_DTYPE))
        if len(p) == 0:
            cells.append("   0 picks      "); continue
        s = B.stats(p, test); lo, hi = B.boot_ci(p)
        cells.append(f"{s['picks']:>4} {100*s['roi']:+5.1f}% [{100*lo:+.0f},{100*hi:+.0f}]")
    print(f"  {k:>7} | " + " | ".join(cells))
