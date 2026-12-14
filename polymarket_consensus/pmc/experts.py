"""Rolling, walk-forward expert ranking.

For each month m and lookback X, wallets are scored using ONLY markets that resolved in
[m - X months, m). The pool chosen for month m is used for decisions made during month m.

  python -m pmc.experts build      # wallet x market aggregates + monthly pools
"""
import argparse
import json

import numpy as np
import pandas as pd

from . import config as C
from .core import ranking_window
from .db import connect
from .lines import build_line_liquidity
from .timeutil import add_months, month_start, month_label

WM_SQL = """
DROP TABLE IF EXISTS wallet_market;
CREATE TABLE wallet_market AS
SELECT t.wallet, t.condition_id, m.league, m.market_type, m.closed_time, m.game_start,
       COUNT(*) AS n_trades,
       SUM(CASE WHEN t.side='BUY' THEN t.price*t.size ELSE 0 END) AS buy_usd,
       SUM(CASE WHEN t.side='SELL' THEN t.price*t.size ELSE 0 END) AS sell_usd,
       SUM(CASE WHEN t.side='BUY' AND t.outcome_index=0 THEN t.size ELSE 0 END) AS buy0,
       SUM(CASE WHEN t.side='BUY' AND t.outcome_index=1 THEN t.size ELSE 0 END) AS buy1,
       SUM(CASE WHEN t.side='SELL' AND t.outcome_index=0 THEN t.size ELSE 0 END) AS sell0,
       SUM(CASE WHEN t.side='SELL' AND t.outcome_index=1 THEN t.size ELSE 0 END) AS sell1,
       -- side-0-equivalent entries (buy 0 at p, or sell 1 at q == buy 0 at 1-q)
       SUM(CASE WHEN t.side='BUY' AND t.outcome_index=0 THEN t.price*t.size
                WHEN t.side='SELL' AND t.outcome_index=1 THEN (1-t.price)*t.size ELSE 0 END) AS in0_usd,
       SUM(CASE WHEN t.side='BUY' AND t.outcome_index=1 THEN t.price*t.size
                WHEN t.side='SELL' AND t.outcome_index=0 THEN (1-t.price)*t.size ELSE 0 END) AS in1_usd,
       SUM(CASE WHEN (t.side='BUY' AND t.outcome_index=0) OR (t.side='SELL' AND t.outcome_index=1)
                THEN t.size ELSE 0 END) AS in0_sh,
       SUM(CASE WHEN (t.side='BUY' AND t.outcome_index=1) OR (t.side='SELL' AND t.outcome_index=0)
                THEN t.size ELSE 0 END) AS in1_sh,
       m.payout0, m.payout1
FROM trades t JOIN markets m ON m.condition_id = t.condition_id
WHERE m.payout0 IS NOT NULL AND m.closed_time IS NOT NULL AND t.ts <= m.closed_time AND {minvol}
GROUP BY t.wallet, t.condition_id;
CREATE INDEX ix_wm_closed ON wallet_market(closed_time);
"""


def build_wallet_market(con):
    build_line_liquidity(con)       # which spread/total lines count (pre-game trading only)
    con.executescript(WM_SQL.replace("{minvol}", C.LINE_OK_SQL))
    con.commit()


def load_wm(con):
    df = pd.read_sql("SELECT * FROM wallet_market", con)
    E0 = df.buy0 - df.sell0
    E1 = df.buy1 - df.sell1
    df["pnl"] = df.sell_usd - df.buy_usd + E0 * df.payout0 + E1 * df.payout1
    net = E0 - E1                                   # side-0 exposure at resolution
    side0 = net > 1e-9
    side1 = net < -1e-9
    avg0 = df.in0_usd / df.in0_sh.replace(0, np.nan)
    avg1 = df.in1_usd / df.in1_sh.replace(0, np.nan)
    df["edge"] = np.where(side0, df.payout0 - avg0, np.where(side1, df.payout1 - avg1, np.nan))
    df["both"] = ((df.buy0 > 0) & (df.buy1 > 0)).astype(int)
    df["vol_usd"] = df.buy_usd + df.sell_usd
    return df


def wallet_stats(w):
    g = w.groupby("wallet")
    s = pd.DataFrame({
        "n_markets": g.size(),
        "pnl": g.pnl.sum(),
        "buy_usd": g.buy_usd.sum(),
        "vol_usd": g.vol_usd.sum(),
        "n_trades": g.n_trades.sum(),
        "both_rate": g.both.mean(),
        "edge": g.edge.mean(),
        "n_edge": g.edge.count(),
        "median_bet": g.buy_usd.median(),
    })
    s["roi"] = s.pnl / s.buy_usd.replace(0, np.nan)
    return s


def bot_flags(s):
    """Market-maker / bot filter. Returns dict reason -> boolean Series."""
    return {
        "two_sided": s.both_rate >= C.BOT_BOTH_SIDES_RATE,
        "hyperactive": (s.n_trades / s.n_markets >= C.BOT_TRADES_PER_MARKET) | (s.n_trades >= C.BOT_TOTAL_TRADES),
        "thin_margin": ((s.pnl.abs() / s.vol_usd.replace(0, np.nan) < C.BOT_THIN_MARGIN)
                        & (s.vol_usd >= C.BOT_THIN_MIN_VOLUME) & (s.n_trades >= C.BOT_THIN_MIN_TRADES)),
    }


def rank(s, score):
    s = s[s.n_markets >= C.MIN_RESOLVED_MARKETS]
    if score in ("roi", "edge"):     # ratio scores are meaningless on tiny capital
        s = s[s.buy_usd >= C.MIN_BUY_NOTIONAL_FOR_ROI]
    if score == "edge":
        s = s[s.n_edge >= C.MIN_RESOLVED_MARKETS]
    s = s[s[score].notna()]
    return s.sort_values([score, "n_markets"], ascending=[False, False])


def build_pools(con, months, lookbacks, leagues, mtypes=None):
    """Pools per bet type (mtype): each type's experts are ranked on that type's markets only;
    mtype 'any' ranks on all bet types combined."""
    mtypes = mtypes or list(C.RANK_ON)
    wm_all = load_wm(con)
    rows, botlog, medrows = [], [], []
    for mt in mtypes:
        wm = wm_all if mt == "any" else wm_all[wm_all.market_type == mt]
        for m in months:
            for X in lookbacks:
                lo, hi = ranking_window(m, X, add_months)
                w = wm[(wm.closed_time >= lo) & (wm.closed_time < hi) & (wm.game_start < hi)]
                if w.empty:
                    continue
                s = wallet_stats(w)
                flags = bot_flags(s)
                bad = pd.Series(False, index=s.index)
                active = s.n_markets >= C.MIN_RESOLVED_MARKETS
                for reason, f in flags.items():
                    botlog.append((m, X, reason, int((f & active).sum()), mt))
                    bad |= f
                botlog.append((m, X, "removed_total", int((bad & active).sum()), mt))
                botlog.append((m, X, "eligible_before_filter", int(active.sum()), mt))
                clean = s[~bad]
                # median bet of every ranked (clean, active) wallet -> used for size threshold
                for wal, mb in clean[clean.n_markets >= C.MIN_RESOLVED_MARKETS].median_bet.items():
                    medrows.append((m, X, wal, float(mb), mt))
                for score in C.SCORES:
                    r = rank(clean, score)
                    for i, wal in enumerate(r.index[:max(C.POOLS_OVERALL)]):
                        rows.append((m, X, score, "all", i + 1, wal, float(r.loc[wal, score]), mt))
                    for lg in leagues:
                        wl = w[w.league == lg]
                        if wl.empty:
                            continue
                        sl = wallet_stats(wl)
                        sl = sl[sl.index.isin(clean.index)]
                        rl = rank(sl, score)
                        for i, wal in enumerate(rl.index[:max(C.POOLS_LEAGUE)]):
                            rows.append((m, X, score, lg, i + 1, wal, float(rl.loc[wal, score]), mt))
                print(f"{mt} {month_label(m)} X={X}: {int(active.sum())} active wallets, "
                      f"{int((bad & active).sum())} removed as bots/MMs", flush=True)
    con.executescript("""
        DROP TABLE IF EXISTS pools; DROP TABLE IF EXISTS bot_log; DROP TABLE IF EXISTS median_bets;
        CREATE TABLE pools (month INTEGER, lookback INTEGER, score TEXT, scope TEXT, rank INTEGER,
                            wallet TEXT, value REAL, mtype TEXT);
        CREATE TABLE bot_log (month INTEGER, lookback INTEGER, reason TEXT, n INTEGER, mtype TEXT);
        CREATE TABLE median_bets (month INTEGER, lookback INTEGER, wallet TEXT, median_bet REAL, mtype TEXT);
        CREATE INDEX ix_pools ON pools(mtype, month, lookback, score, scope);
        CREATE INDEX ix_med ON median_bets(mtype, month, lookback);
    """)
    con.executemany("INSERT INTO pools VALUES (?,?,?,?,?,?,?,?)", rows)
    con.executemany("INSERT INTO bot_log VALUES (?,?,?,?,?)", botlog)
    con.executemany("INSERT INTO median_bets VALUES (?,?,?,?,?)", medrows)
    con.commit()


def months_between(t0, t1):
    out, m = [], month_start(t0)
    while m < t1:
        out.append(m)
        m = add_months(m, 1)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build"])
    ap.add_argument("--lookbacks", nargs="+", type=int, default=list(C.LOOKBACK_MONTHS))
    ap.add_argument("--leagues", nargs="+", default=list(C.LEAGUES))
    ap.add_argument("--types", nargs="+", default=list(C.RANK_ON), help="bet types to rank on ('any' = combined)")
    a = ap.parse_args(argv)
    con = connect()
    print("building wallet x market table ...", flush=True)
    build_wallet_market(con)
    lo, hi = con.execute("SELECT MIN(game_start), MAX(game_start) FROM markets WHERE payout0 IS NOT NULL").fetchone()
    build_pools(con, months_between(lo, hi + 1), a.lookbacks, a.leagues, a.types)


if __name__ == "__main__":
    main()
