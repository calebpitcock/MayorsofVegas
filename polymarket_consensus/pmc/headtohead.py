"""Sharps vs highest-return bettors on the same game (user question 2026-12-15). Exploratory, all past games.

For each bet type and agreement level K: games where BOTH lists qualified (K+ agree, at most 1 against, top 200,
last 3 months, 15-min wait). Same side or opposite sides? When they split, which side won, and what each side
returned at the price you'd have paid. Run: python -m pmc.headtohead"""
import json
import pickle
from collections import defaultdict

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from .db import connect


def direction(mt, label, outcomes_side):
    """Comparable 'side' across different lines of one game: team name (game winner, spread) or Over/Under."""
    return outcomes_side


def main():
    con = connect()
    out = {}
    for mt in ("moneyline", "spreads", "totals"):
        sh = pickle.load(open(C.OUT_DIR / f"clv_picks_{mt}.pkl", "rb"))
        pr = pickle.load(open(C.OUT_DIR / f"allsplits_{mt}.pkl", "rb"))
        names = {cid: json.loads(o or "[]") for cid, o in con.execute(
            "SELECT condition_id, outcomes FROM markets WHERE market_type=?", (mt,))}
        for K in (5, 7):
            rows = {}
            for who, src, score in (("sharps", sh, "clv"), ("return", pr, "roi")):
                p = src["picks"].get((3, score, "all", 200, 0.5, None, K, 1, 15, None), np.array([], dtype=B.PICK_DTYPE))
                t = src["test"]
                for r in p:
                    cid = t.condition_id.iloc[r["mi"]]
                    ev = t.event_id.iloc[r["mi"]]
                    nm = names.get(cid) or ["side 0", "side 1"]
                    rows.setdefault(ev, {})[who] = dict(cid=cid, side_name=nm[int(r["side"])], won=float(r["payout"]),
                                                       price=float(r["price"]), pnl=float(r["pnl"]), tau=int(r["tau"]))
            both = {ev: d for ev, d in rows.items() if len(d) == 2}
            same = [d for d in both.values() if d["sharps"]["side_name"] == d["return"]["side_name"]]
            split = [d for d in both.values() if d["sharps"]["side_name"] != d["return"]["side_name"]]
            def summ(lst, who):
                if not lst:
                    return None
                return dict(n=len(lst), win_rate=float(np.mean([d[who]["won"] for d in lst])),
                            avg_price=float(np.mean([d[who]["price"] for d in lst])),
                            roi=float(sum(d[who]["pnl"] for d in lst) / (len(lst) * C.STAKE)))
            n_sh = sum(1 for d in rows.values() if "sharps" in d)
            n_re = sum(1 for d in rows.values() if "return" in d)
            res = dict(sharps_games=n_sh, return_games=n_re, both=len(both), same_side=len(same), opposite=len(split),
                       same_side_result=summ(same, "sharps"), split_sharps=summ(split, "sharps"),
                       split_return=summ(split, "return"),
                       split_games=[dict(sharps=d["sharps"]["side_name"], ret=d["return"]["side_name"],
                                         sharps_won=d["sharps"]["won"], day=pd.to_datetime(d["sharps"]["tau"], unit="s")
                                         .strftime("%Y-%m-%d")) for d in split])
            out[f"{mt}_K{K}"] = res
            print(f"\n{mt}, {K}+ agree: sharps qualified on {n_sh} games, highest-return on {n_re}; both on {len(both)}"
                  f" -> same side {len(same)}, opposite sides {len(split)}")
            if same:
                s = res["same_side_result"]
                print(f"  both on the same side: won {100*s['win_rate']:.0f}% at avg {100*s['avg_price']:.0f}c, ROI {100*s['roi']:+.1f}%")
            if split:
                a, b = res["split_sharps"], res["split_return"]
                print(f"  split: sharps' side won {100*a['win_rate']:.0f}% (avg price {100*a['avg_price']:.0f}c, ROI "
                      f"{100*a['roi']:+.1f}%); return side won {100*b['win_rate']:.0f}% (avg {100*b['avg_price']:.0f}c, "
                      f"ROI {100*b['roi']:+.1f}%)")
                for g in res["split_games"][:12]:
                    w = "sharps" if g["sharps_won"] == 1 else "return" if g["sharps_won"] == 0 else "push"
                    print(f"    {g['day']}: sharps {g['sharps']} vs return {g['ret']} -> {w}")
    json.dump(out, open(C.OUT_DIR / "headtohead.json", "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
