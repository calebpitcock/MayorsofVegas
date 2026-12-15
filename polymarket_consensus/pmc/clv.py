"""Test 2 (2026-12-14): rank wallets by closing-line value (CLV) instead of profit, and check whether it lasts.

CLV of a wallet on a game = its pre-game trades marked at the game's closing (last pre-game) price:
  in0_sh * close0 - in0_usd + in1_sh * (1 - close0) - in1_usd     (side-0 / side-1 equivalent entries)
Positive = they bought cheaper than where the market ended up before kickoff. CLV is known at game start,
so a month's ranking uses games that STARTED before that month (and settled before it, like the profit ranking).
"""
import sqlite3
import time

import numpy as np
import pandas as pd

from . import config as C
from .db import connect
from .timeutil import add_months, iso, month_start

PRE_SQL = """
DROP TABLE IF EXISTS wallet_market_pre;
CREATE TABLE wallet_market_pre AS
SELECT t.wallet, t.condition_id, COUNT(*) AS n_trades,
       SUM(CASE WHEN (t.side='BUY' AND t.outcome_index=0) OR (t.side='SELL' AND t.outcome_index=1)
                THEN t.size ELSE 0 END) AS in0_sh,
       SUM(CASE WHEN t.side='BUY' AND t.outcome_index=0 THEN t.price*t.size
                WHEN t.side='SELL' AND t.outcome_index=1 THEN (1-t.price)*t.size ELSE 0 END) AS in0_usd,
       SUM(CASE WHEN (t.side='BUY' AND t.outcome_index=1) OR (t.side='SELL' AND t.outcome_index=0)
                THEN t.size ELSE 0 END) AS in1_sh,
       SUM(CASE WHEN t.side='BUY' AND t.outcome_index=1 THEN t.price*t.size
                WHEN t.side='SELL' AND t.outcome_index=0 THEN (1-t.price)*t.size ELSE 0 END) AS in1_usd,
       MAX(CASE WHEN t.side='BUY' AND t.outcome_index=0 THEN 1 ELSE 0 END) AS bought0,
       MAX(CASE WHEN t.side='BUY' AND t.outcome_index=1 THEN 1 ELSE 0 END) AS bought1
FROM trades t JOIN markets m ON m.condition_id = t.condition_id
WHERE m.payout0 IS NOT NULL AND m.game_start IS NOT NULL AND t.ts < m.game_start AND {ok}
GROUP BY t.wallet, t.condition_id;
"""


def closing_prices(con):
    """Side-0 closing price per market: median side-0-implied price of the last 5 aggressor trades before start."""
    mk = con.execute(f"""SELECT m.condition_id, m.game_start FROM markets m WHERE m.payout0 IS NOT NULL
        AND m.game_start IS NOT NULL AND {C.LINE_OK_SQL}""").fetchall()
    out = {}
    for cid, start in mk:
        rows = con.execute("""SELECT outcome_index, side, price FROM taker_trades WHERE condition_id=? AND ts<?
            ORDER BY ts DESC LIMIT 5""", (cid, start)).fetchall()
        if rows:
            out[cid] = float(np.median([(p if oi == 0 else 1 - p) if sd == "BUY" else (1 - p if oi == 0 else p)
                                        for oi, sd, p in rows]))
    return out


def cmd_clv(a):
    con = connect()
    t0 = time.time()
    have = con.execute("SELECT 1 FROM sqlite_master WHERE name='wallet_market_pre'").fetchone()
    if not have:
        print("building pre-game wallet x market table ...", flush=True)
        con.executescript(PRE_SQL.replace("{ok}", C.LINE_OK_SQL))
        con.commit()
        print(f"  done in {time.time() - t0:.0f}s", flush=True)
    close = closing_prices(con)
    print(f"closing prices for {len(close)} markets ({time.time() - t0:.0f}s)", flush=True)
    mk = pd.read_sql("""SELECT condition_id, market_type, game_start, closed_time FROM markets
        WHERE payout0 IS NOT NULL AND game_start IS NOT NULL""", con)
    mk["c0"] = mk.condition_id.map(close)
    pre = pd.read_sql("""SELECT wallet, condition_id, n_trades, in0_sh, in0_usd, in1_sh, in1_usd,
        bought0 * bought1 AS both FROM wallet_market_pre""", con).merge(mk, on="condition_id")
    pre = pre[pre.c0.notna()]
    pre["clv"] = pre.in0_sh * pre.c0 - pre.in0_usd + pre.in1_sh * (1 - pre.c0) - pre.in1_usd
    pre["stake"] = pre.in0_usd + pre.in1_usd
    pre["month_c"] = [month_start(int(t)) for t in pre.closed_time]
    pre = pre[["wallet", "market_type", "game_start", "closed_time", "month_c", "clv", "stake", "both", "n_trades"]]
    months = [add_months(1764547200, i) for i in range(12)]          # Dec 2025 .. Nov 2026
    tops = {}
    for mt in C.MARKET_TYPES:                                        # 1) rankings, from pre-game data only
        P = pre[pre.market_type == mt]
        for m in months:
            lo = add_months(m, -3)
            win = P[(P.game_start >= lo) & (P.game_start < m) & (P.closed_time < m)]
            g = win.groupby("wallet").agg(n=("clv", "size"), clv=("clv", "sum"), stake=("stake", "sum"),
                                          both=("both", "mean"), trades=("n_trades", "sum"))
            g = g[(g.n >= C.MIN_RESOLVED_MARKETS) & (g.stake > 0) & (g.both < C.BOT_BOTH_SIDES_RATE)
                  & (g.trades / g.n < C.BOT_TRADES_PER_MARKET) & (g.trades < C.BOT_TOTAL_TRADES)]
            g["rate"] = g.clv / g.stake
            top = g.sort_values("rate", ascending=False).head(200)
            tops[(mt, m)] = (len(g), set(top.index), float(top.rate.mean()) if len(top) else None)
    # 2) actual results of those wallets only (same table and metric as the profit-ranked check)
    allw = set().union(*(t[1] for t in tops.values()))
    con.execute("DROP TABLE IF EXISTS temp.topw")
    con.execute("CREATE TEMP TABLE topw(wallet TEXT PRIMARY KEY)")
    con.executemany("INSERT INTO temp.topw VALUES (?)", [(w,) for w in allw])
    wm = pd.read_sql("""SELECT w.wallet, w.market_type, w.closed_time, w.buy_usd,
        w.sell_usd - w.buy_usd + (w.buy0 - w.sell0) * w.payout0 + (w.buy1 - w.sell1) * w.payout1 AS pnl
        FROM wallet_market w JOIN temp.topw t ON t.wallet = w.wallet""", con)
    wm["month"] = [month_start(int(t)) for t in wm.closed_time]
    report = {}
    for mt in C.MARKET_TYPES:
        P, W = pre[pre.market_type == mt], wm[wm.market_type == mt]
        rows = []
        for m in months:
            n_ranked, top, past = tops[(mt, m)]
            nxt = W[(W.month == m) & W.wallet.isin(top)]
            nclv = P[(P.month_c == m) & P.wallet.isin(top)]
            rows.append(dict(month=iso(m)[:7], ranked=n_ranked, top=len(top), bets=len(nxt),
                             pnl=float(nxt.pnl.sum()), staked=float(nxt.buy_usd.sum()),
                             next_clv=float(nclv.clv.sum() / nclv.stake.sum()) if nclv.stake.sum() else None,
                             past_clv=past))
        df = pd.DataFrame(rows)
        df["roi"] = df.pnl / df.staked.replace(0, np.nan)
        tot = df.pnl.sum() / df.staked.sum() if df.staked.sum() else float("nan")
        report[mt] = dict(months=rows, overall_roi=float(tot), months_positive=int((df.roi > 0).sum()),
                          n_months=int(df.roi.notna().sum()))
        print(f"\n{mt}: top 200 by price quality (CLV, last 3 months), their own results the next month")
        print(df[["month", "ranked", "bets", "roi", "past_clv", "next_clv"]].round(3).to_string(index=False))
        print(f"  overall: ROI {tot:+.3f}; months positive {report[mt]['months_positive']} of {report[mt]['n_months']}")
    import json
    json.dump(report, open(C.OUT_DIR / "clv_persistence.json", "w"), indent=1, default=str)


def load_pre(con):
    close = closing_prices(con)
    mk = pd.read_sql("""SELECT condition_id, market_type, game_start, closed_time FROM markets
        WHERE payout0 IS NOT NULL AND game_start IS NOT NULL""", con)
    mk["c0"] = mk.condition_id.map(close)
    pre = pd.read_sql("""SELECT wallet, condition_id, n_trades, in0_sh, in0_usd, in1_sh, in1_usd,
        bought0 * bought1 AS both FROM wallet_market_pre""", con).merge(mk, on="condition_id")
    pre = pre[pre.c0.notna()]
    pre["clv"] = pre.in0_sh * pre.c0 - pre.in0_usd + pre.in1_sh * (1 - pre.c0) - pre.in1_usd
    pre["stake"] = pre.in0_usd + pre.in1_usd
    return pre[["wallet", "market_type", "game_start", "closed_time", "clv", "stake", "both", "n_trades"]]


def rank_clv(P, m, n=200):
    """Top n wallets by CLV rate over games that started (and settled) in the 3 months before month m."""
    lo = add_months(m, -3)
    win = P[(P.game_start >= lo) & (P.game_start < m) & (P.closed_time < m)]
    g = win.groupby("wallet").agg(n=("clv", "size"), clv=("clv", "sum"), stake=("stake", "sum"),
                                  both=("both", "mean"), trades=("n_trades", "sum"))
    g = g[(g.n >= C.MIN_RESOLVED_MARKETS) & (g.stake > 0) & (g.both < C.BOT_BOTH_SIDES_RATE)
          & (g.trades / g.n < C.BOT_TRADES_PER_MARKET) & (g.trades < C.BOT_TOTAL_TRADES)]
    g["rate"] = g.clv / g.stake
    return g.sort_values("rate", ascending=False).head(n)


def cmd_clv_picks(a):
    """Pre-registered follow-up (only for bet types that passed the CLV gate): agreement picks from the CLV-ranked
    top 200, every combination, judged by the monthly re-pick procedure (test 1's bar). Pool rows are added to the
    database for the run and removed afterwards."""
    import pickle
    from . import backtest as B
    from .research import repick
    mt = a.type
    con = connect()
    P = load_pre(con)
    P = P[P.market_type == mt]
    months = [add_months(1764547200, i) for i in range(13)]          # Dec 2025 .. Dec 2026
    pool_rows, med_rows = [], []
    for m in months:
        top = rank_clv(P, m)
        pool_rows += [(m, 3, "clv", "all", r, w, float(v), mt) for r, (w, v) in enumerate(top.rate.items(), 1)]
        have = {w for (w,) in con.execute("SELECT wallet FROM median_bets WHERE month=? AND lookback=3 AND mtype=?",
                                          (m, mt))}
        miss = [w for w in top.index if w not in have]
        if miss:   # same definition as experts.py: median USD bought per game, games settled in the window
            q = pd.read_sql(f"""SELECT wallet, buy_usd FROM wallet_market WHERE market_type=? AND closed_time>=?
                AND closed_time<? AND game_start<? AND wallet IN ({','.join('?' * len(miss))})""", con,
                            params=[mt, add_months(m, -3), m, m] + miss)
            med_rows += [(m, 3, w, float(v), mt) for w, v in q.groupby("wallet").buy_usd.median().items()]
    con.executemany("INSERT INTO pools VALUES (?,?,?,?,?,?,?,?)", pool_rows)
    con.executemany("INSERT INTO median_bets VALUES (?,?,?,?,?)", med_rows)
    con.commit()
    try:
        B.G.update(B.load_context(con, list(C.LOOKBACK_MONTHS), mt))
        test = B.G["test"]
        jobs = [((3, "clv", "all", n), ("train", "valid", "holdout"), C.Y_VALUES, C.W_HOURS, C.K_VALUES,
                 C.M_VALUES, C.D_MINUTES, C.PRICE_BANDS) for n in C.POOLS_OVERALL]
        picks = B.run_many(jobs, a.procs)
    finally:
        con.execute("DELETE FROM pools WHERE score='clv'")
        con.executemany("DELETE FROM median_bets WHERE month=? AND lookback=? AND wallet=? AND median_bet=? AND mtype=?",
                        med_rows)
        con.commit()
    test2 = test.copy()
    test2["closed_time"] = test2.closed_time.astype("int64")
    pickle.dump(dict(picks=picks, test=test2), open(C.OUT_DIR / f"clv_picks_{mt}.pkl", "wb"))
    import json
    res = {}
    for window in (3, 6):
        p, log = repick(picks, test2, window)
        s = B.stats(p, test2) if len(p) else dict(picks=0)
        s["ci"] = B.boot_ci(p) if len(p) > 1 else None
        res[f"repick_{window}"] = dict(summary=s, months=log)
        print(f"{mt} CLV pools, monthly re-pick window={window}: {s.get('picks')} picks, "
              f"ROI {s.get('roi', float('nan')):+.3f}, CI {s.get('ci')}")
        for r in log:
            if r["combo"]:
                print(f"  {r['month']}: {r['combo']} past {r['past_picks']} {r['past_roi']:+.2f} -> "
                      f"{r['picks']} picks {r['roi']}")
    # extra (NOT the pass/fail): the earlier over/under rule's settings, with CLV-ranked bettors instead
    k = (3, "clv", "all", 200, 0.5, 1, 3, 1, 1, None)
    p = picks.get(k, np.array([], dtype=B.PICK_DTYPE))
    res["same_settings_as_old_rule"] = {sp: B.stats(p, test2, sp) for sp in ("train", "valid", "holdout")}
    print("same settings as the old over/under rule, CLV bettors:", res["same_settings_as_old_rule"])
    json.dump(res, open(C.OUT_DIR / f"clv_picks_{mt}.json", "w"), indent=1, default=str)
