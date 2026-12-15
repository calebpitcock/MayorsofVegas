"""If both lists agree on a game winner, what would betting the OTHER side have paid? (user question 2026-12-15)
Same entry time, real price available for the other side then (last trade <= 6 h old), fees included.
Exploratory: the pattern was spotted after many comparisons. Run: python -m pmc.fade"""
import pickle

import numpy as np

from . import backtest as B
from . import config as C
from .core import bet_pnl, market_fee_rate, price_at
from .db import connect

mt = "moneyline"
sh = pickle.load(open(C.OUT_DIR / f"clv_picks_{mt}.pkl", "rb"))
pr = pickle.load(open(C.OUT_DIR / f"allsplits_{mt}.pkl", "rb"))
B.G.update(B.load_context(connect(), list(C.LOOKBACK_MONTHS), mt))
T = B.G["test"].set_index("condition_id")
for K in (5, 7):
    picks = {}
    for who, src, score in (("sharps", sh, "clv"), ("return", pr, "roi")):
        p = src["picks"].get((3, score, "all", 200, 0.5, None, K, 1, 15, None), np.array([], dtype=B.PICK_DTYPE))
        for r in p:
            picks.setdefault(src["test"].condition_id.iloc[r["mi"]], {})[who] = r
    rows = []
    for cid, d in picks.items():
        if len(d) < 2 or d["sharps"]["side"] != d["return"]["side"]:
            continue
        tau = int(max(d["sharps"]["tau"], d["return"]["tau"]))      # when both had agreed
        side = int(d["sharps"]["side"])
        row = T.loc[cid]
        pays = (row.payout0, row.payout1)
        fee = market_fee_rate(row.fees_enabled, row.fee_rate, tau, row.league, C.FEE_SCHEDULE)
        agg = B.G["agg"][cid]
        p_with, p_opp = price_at(agg[side], tau, C.MAX_PRICE_AGE_SEC), price_at(agg[1 - side], tau, C.MAX_PRICE_AGE_SEC)
        if p_with is None or p_opp is None:
            continue
        rows.append((row.split, tau, pays[side], p_with, bet_pnl(p_with, pays[side], fee, C.STAKE),
                     pays[1 - side], p_opp, bet_pnl(p_opp, pays[1 - side], fee, C.STAKE)))
    a = np.array([r[1:] for r in rows], dtype=float)
    sp = np.array([r[0] for r in rows])
    print(f"\ngame winner, both lists agree ({K}+ each): {len(rows)} games")
    for name, cw, cp, cpn in (("with them", 1, 2, 3), ("against them", 4, 5, 6)):
        roi = a[:, cpn].sum() / (len(a) * C.STAKE)
        arr = np.array([(0, 0, int(t), int(t), 0.5, 0.5, x, 0, 0) for t, x in zip(a[:, 0], a[:, cpn])], dtype=B.PICK_DTYPE)
        lo, hi = B.boot_ci(arr)
        per = " / ".join(f"{s}: {int((sp == s).sum())} games {100 * a[sp == s, cpn].sum() / max(1, (sp == s).sum() * C.STAKE):+.0f}%"
                         for s in ("train", "valid", "holdout"))
        print(f"  bet {name:12}: won {100 * a[:, cw].mean():.0f}% at avg {100 * a[:, cp].mean():.0f}c -> ROI {100 * roi:+.1f}% "
              f"(range {100 * lo:+.0f}% to {100 * hi:+.0f}%) | {per}")
