"""Follow-up tests (2026-12-14, pre-registered in DECISIONS.md). Analysis only: nothing here changes a locked rule.

  python -m pmc.research allsplits --type spreads   # every combination on every month (input for repick)
  python -m pmc.research repick --type spreads      # test 1: re-pick the best combination each month
  python -m pmc.research delay --type spreads       # test 3: what following late costs
  python -m pmc.research clv                        # test 2: rank wallets by price quality, check if it lasts
"""
import argparse
import json
import pickle
import time

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from .core import price_at
from .db import connect
from .timeutil import add_months, iso, month_start

OUT = C.OUT_DIR


def allsplits_file(mt):
    return OUT / f"allsplits_{mt}.pkl"


def cmd_allsplits(a):
    con = connect()
    t0 = time.time()
    B.G.update(B.load_context(con, list(C.LOOKBACK_MONTHS), a.type))
    test = B.G["test"]
    jobs = [(pk, ("train", "valid", "holdout"), C.Y_VALUES, C.W_HOURS, C.K_VALUES, C.M_VALUES, C.D_MINUTES,
             C.PRICE_BANDS) for pk in B.pooldefs(list(C.LOOKBACK_MONTHS), a.type)]
    picks = B.run_many(jobs, a.procs)
    with open(allsplits_file(a.type), "wb") as f:
        pickle.dump(dict(picks=picks, test=test[["condition_id", "event_id", "league", "game_start", "closed_time",
                                                 "split"]], bt_start=B.G["bt_start"]), f)
    print(f"{a.type}: {len(picks)} combos with picks, {len(test)} markets, {time.time() - t0:.0f}s", flush=True)


# ------------------------------------------------------------------ test 1: monthly re-pick


def repick(picks, test, window, min_picks=30):
    """Each month m: choose the combo with the best ROI over picks whose game SETTLED in [m - window, m); bet it in m.
    Returns (chained picks array, list of monthly choices)."""
    closed = test.closed_time.values.astype(np.int64)
    keys = list(picks)
    arrs = [picks[k] for k in keys]
    taus = [p["tau"] for p in arrs]
    clo = [closed[p["mi"]] for p in arrs]
    lo_all = min(int(t.min()) for t in taus if len(t))
    hi_all = max(int(t.max()) for t in taus if len(t))
    m = add_months(month_start(lo_all), window)
    out, log = [], []
    while m <= hi_all:
        lo, nxt = add_months(m, -window), add_months(m, 1)
        best, best_roi, best_n = None, -np.inf, 0
        for i, p in enumerate(arrs):
            sel = (clo[i] >= lo) & (clo[i] < m) & (taus[i] < m)
            n = int(sel.sum())
            if n < min_picks:
                continue
            roi = p["pnl"][sel].sum() / (n * C.STAKE)
            if roi > best_roi:
                best, best_roi, best_n = i, roi, n
        if best is not None:
            p = arrs[best]
            cur = p[(taus[best] >= m) & (taus[best] < nxt)]
            out.append(cur)
            log.append(dict(month=iso(m)[:7], combo=B.key_dict(keys[best]), past_picks=best_n,
                            past_roi=float(best_roi), picks=len(cur),
                            roi=float(cur["pnl"].sum() / (len(cur) * C.STAKE)) if len(cur) else None))
        else:
            log.append(dict(month=iso(m)[:7], combo=None))
        m = nxt
    allp = np.concatenate(out) if out else np.array([], dtype=B.PICK_DTYPE)
    return allp, log


def cmd_repick(a):
    d = pickle.load(open(allsplits_file(a.type), "rb"))
    test = d["test"]
    res = {}
    for window in (3, 6):
        p, log = repick(d["picks"], test, window)
        s = B.stats(p, test) if len(p) else dict(picks=0)
        s["ci"] = B.boot_ci(p) if len(p) > 1 else None
        s["n_days"] = int(len(np.unique(p["tau"] // 86400))) if len(p) else 0
        res[window] = dict(summary=s, months=log)
        print(f"\n{a.type} window={window} mo: {s.get('picks')} picks, ROI {s.get('roi', float('nan')):+.3f}, "
              f"CI {s.get('ci')}")
        for r in log:
            if r["combo"]:
                c = r["combo"]
                print(f"  {r['month']}: K={c['K']} M={c['M']} N={c['N']} {c['score']} X={c['X']} W={c['W']} "
                      f"D={c['D']} | past {r['past_picks']} picks {r['past_roi']:+.2f} -> this month "
                      f"{r['picks']} picks {('%+.2f' % r['roi']) if r['roi'] is not None else '-'}")
            else:
                print(f"  {r['month']}: no combination had {30} picks yet")
    json.dump(res, open(OUT / f"repick_{a.type}.json", "w"), indent=1, default=str)


# ------------------------------------------------------------------ test 3: delay


def cmd_delay(a):
    """Price at the signal vs. our entry after D minutes, and ROI by D."""
    P = B.paths(a.type)
    choice = json.load(open(P["choice"]))
    X, score, scope, N, y, w, kk, m, dmin, band = choice["chosen"]["key"]
    con = connect()
    B.G.update(B.load_context(con, list(C.LOOKBACK_MONTHS), a.type))
    test = B.G["test"]
    ds = (1, 5, 15, 30, 60)
    rules = {"chosen rule": ((X, score, scope, N), y, w, kk, m),
             "broad signal (K=2, M=0, top 200)": ((6, "roi", "all", 200), 0.5, None, 2, 0)}
    out = {}
    for name, (pk, yy, ww, kv, mv) in rules.items():
        r = B.run_pooldef((pk, ("train", "valid", "holdout"), (yy,), (ww,), (kv,), (mv,), ds, (None,)))
        rows = []
        for dm in ds:
            p = r.get(pk + (yy, ww, kv, mv, dm, None), np.array([], dtype=B.PICK_DTYPE))
            moves = []
            for x in p:
                agg = B.G["agg"][test.condition_id.iloc[x["mi"]]]
                p0 = price_at(agg[x["side"]], int(x["t_fire"]), C.price_age(a.type))
                if p0 is not None:
                    moves.append(x["price"] - p0)
            s = B.stats(p, test)
            rows.append(dict(D=dm, picks=s.get("picks", 0), roi=s.get("roi"), avg_price=s.get("avg_price"),
                             avg_move_cents=100 * float(np.mean(moves)) if moves else None))
        out[name] = rows
        print(f"\n{a.type} - {name}")
        for rr in rows:
            mv_ = "-" if rr["avg_move_cents"] is None else f"{rr['avg_move_cents']:+.2f}c"
            print(f"  wait {rr['D']:>2} min: {rr['picks']:>5} picks, ROI {rr['roi'] if rr['roi'] is None else round(rr['roi'], 3)}, "
                  f"price moved {mv_} vs. the signal")
    json.dump(out, open(OUT / f"delay_{a.type}.json", "w"), indent=1, default=str)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["allsplits", "repick", "delay", "clv", "clv_picks"])
    ap.add_argument("--type", default="moneyline", choices=list(C.MARKET_TYPES))
    ap.add_argument("--procs", type=int, default=4)
    a = ap.parse_args(argv)
    if a.cmd in ("clv", "clv_picks"):
        from . import clv
        return {"clv": clv.cmd_clv, "clv_picks": clv.cmd_clv_picks}[a.cmd](a)
    {"allsplits": cmd_allsplits, "repick": cmd_repick, "delay": cmd_delay}[a.cmd](a)


if __name__ == "__main__":
    main()
