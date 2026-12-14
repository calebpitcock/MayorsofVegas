"""End-to-end leak tests on a tiny synthetic SQLite database."""
from datetime import datetime, timezone

import numpy as np

from pmc import backtest as B
from pmc import experts as E
from pmc.db import connect


def ts(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())


def add_market(con, cid, start, closed, payout0, league="nba", mtype="moneyline", event=None, volume=1e6):
    raw = '{"line": -1.5}' if mtype != "moneyline" else "{}"
    con.execute("INSERT INTO markets (condition_id, event_id, league, market_type, game_start, closed_time, closed,"
                " payout0, payout1, volume, raw) VALUES (?,?,?,?,?,?,1,?,?,?,?)",
                (cid, event or cid, league, mtype, start, closed, payout0, 1 - payout0, volume, raw))
    for kind in ("all", "taker"):
        con.execute("INSERT INTO pull_state VALUES (?,?,0,0,0)", (cid, kind))


def trade(con, cid, wallet, oi, side, price, size, t):
    con.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,NULL)", (cid, wallet, oi, side, price, size, t))


def taker(con, cid, price, size, t, oi=0, side="BUY"):
    con.execute("INSERT INTO taker_trades VALUES (?,?,?,?,?,?)", (cid, oi, side, price, size, t))


def liquid(con, cid, t, usd=2500):
    """Public (non-expert) aggressor trading of `usd` at time t: makes a spread/total line count from t on."""
    taker(con, cid, 0.5, usd / 0.5, t, oi=1, side="SELL")


def expert_tables(con):
    con.executescript("""CREATE TABLE pools (month INTEGER, lookback INTEGER, score TEXT, scope TEXT, rank INTEGER,
                                             wallet TEXT, value REAL, mtype TEXT);
                         CREATE TABLE median_bets (month INTEGER, lookback INTEGER, wallet TEXT, median_bet REAL,
                                                   mtype TEXT);""")


def build_db(tmp_path):
    con = connect(tmp_path / "t.sqlite")
    # 22 October markets: 'steady' wins small each time, 'late' loses small each time
    for i in range(22):
        day = 1 + i
        st = ts(f"2026-10-{day:02d}T20:00:00")
        cid = f"oct{i}"
        add_market(con, cid, st, st + 3 * 3600, 1.0)
        trade(con, cid, "steady", 0, "BUY", 0.5, 20, st - 3600)
        trade(con, cid, "late", 1, "BUY", 0.5, 20, st - 3600)
    # one market resolving Nov 2 where 'late' wins enormously
    st = ts("2026-11-02T01:00:00")
    add_market(con, "nov_big", st, st + 3 * 3600, 0.0)
    trade(con, "nov_big", "late", 1, "BUY", 0.1, 100000, st - 3600)
    # a trade AFTER resolution must be ignored by the ranking table
    trade(con, "oct0", "steady", 0, "SELL", 0.99, 20, ts("2026-10-01T20:00:00") + 10 * 3600)
    con.commit()
    return con


def test_ranking_uses_only_markets_resolved_before_month(tmp_path, monkeypatch):
    monkeypatch.setattr(E.C, "MIN_RESOLVED_MARKETS", 20)
    con = build_db(tmp_path)
    E.build_wallet_market(con)
    nov, dec = ts("2026-11-01"), ts("2026-12-01")
    E.build_pools(con, [nov, dec], [3], ["nba"])
    top = dict(con.execute("SELECT month, wallet FROM pools WHERE score='pnl' AND scope='all' AND rank=1"))
    assert top[nov] == "steady"     # Nov 2 windfall is invisible on Nov 1
    assert top[dec] == "late"       # ...and visible on Dec 1
    # post-resolution trade excluded from aggregates
    n = con.execute("SELECT n_trades FROM wallet_market WHERE wallet='steady' AND condition_id='oct0'").fetchone()[0]
    assert n == 1


def test_grid_never_simulates_holdout_and_ignores_post_start_trades(tmp_path, monkeypatch):
    con = connect(tmp_path / "g.sqlite")
    # pools for each month: a,b,c are experts
    months = [ts(f"2026-{m:02d}-01") for m in range(1, 13)]
    con.executescript("""CREATE TABLE pools (month INTEGER, lookback INTEGER, score TEXT, scope TEXT, rank INTEGER,
                                             wallet TEXT, value REAL, mtype TEXT);
                         CREATE TABLE median_bets (month INTEGER, lookback INTEGER, wallet TEXT, median_bet REAL,
                                                   mtype TEXT);""")
    for mth in months:
        for r, w in enumerate("abc", 1):
            con.execute("INSERT INTO pools VALUES (?,?,?,?,?,?,0,'moneyline')", (mth, 1, "pnl", "all", r, w))
            con.execute("INSERT INTO median_bets VALUES (?,?,?,10,'moneyline')", (mth, 1, w))
    # 10 markets Feb..Nov; experts a,b buy side 0 before start; c buys AFTER start
    for i in range(10):
        st = ts(f"2026-{i + 2:02d}-15T20:00:00")
        cid = f"m{i}"
        add_market(con, cid, st, st + 3 * 3600, 1.0)
        trade(con, cid, "a", 0, "BUY", 0.5, 100, st - 7200)
        trade(con, cid, "b", 0, "BUY", 0.5, 100, st - 3600)
        trade(con, cid, "c", 0, "BUY", 0.5, 100, st + 60)
        con.execute("INSERT INTO taker_trades VALUES (?,?,?,?,?,?)", (cid, 0, "BUY", 0.55, 10, st - 3000))
        # expert b's own taker fill at a better price, at the signal second: must never be our price
        con.execute("INSERT INTO taker_trades VALUES (?,?,?,?,?,?)", (cid, 0, "BUY", 0.5, 100, st - 3600))
        con.execute("INSERT INTO taker_trades VALUES (?,?,?,?,?,?)", (cid, 0, "BUY", 0.95, 10, st + 30))
    # warm-up market in January so the backtest starts in February
    add_market(con, "jan", ts("2026-01-01T00:00:00"), ts("2026-01-01T03:00:00"), 1.0)
    con.commit()
    B.G.clear()
    B.G.update(B.load_context(con, [1]))
    test = B.G["test"]
    assert set(test.split) == {"train", "valid", "holdout"}
    res = B.run_pooldef(((1, "pnl", "all", 50), ("train", "valid"), (1.0,), (None,), (2, 3), (0,), (15,), (None,)))
    p = res[(1, "pnl", "all", 50, 1.0, None, 2, 0, 15, None)]
    assert len(p) > 0
    assert set(test.split.values[p["mi"]]) <= {"train", "valid"}          # holdout untouched
    assert np.all(p["price"] == 0.55)          # never the post-start 0.95, never expert b's own 0.50 fill
    assert np.all(p["t_fire"] == test.game_start.values[p["mi"]] - 3600)   # fired on b's trade
    assert (1, "pnl", "all", 50, 1.0, None, 3, 0, 15, None) not in res     # c's post-start trade ignored


def test_spread_results_never_leak_into_game_winner_ranking(tmp_path, monkeypatch):
    monkeypatch.setattr(E.C, "MIN_RESOLVED_MARKETS", 20)
    con = build_db(tmp_path)
    # 'late' wins big on 22 October SPREAD markets: must not lift them in the game-winner ranking
    for i in range(22):
        st = ts(f"2026-10-{1 + i:02d}T20:00:00")
        add_market(con, f"sp{i}", st, st + 3 * 3600, 0.0, mtype="spreads", event=f"oct{i}")
        trade(con, f"sp{i}", "late", 1, "BUY", 0.5, 5000, st - 3600)
        liquid(con, f"sp{i}", st - 7200)
    con.commit()
    # a thin spread line (< $2,000 traded BEFORE the game) where 'steady' wins big must be ignored, even though
    # its final volume is huge: the volume came during the game, which a pre-game rule can't know (audit test a)
    st = ts("2026-10-25T20:00:00")
    add_market(con, "tiny", st, st + 3 * 3600, 1.0, mtype="spreads", event="tiny", volume=10 ** 6)
    trade(con, "tiny", "steady", 0, "BUY", 0.01, 10 ** 7, st - 3600)
    liquid(con, "tiny", st - 3600, usd=500)
    liquid(con, "tiny", st + 600, usd=50_000)            # in-game trading
    con.commit()
    E.build_wallet_market(con)
    assert not con.execute("SELECT 1 FROM wallet_market WHERE condition_id='tiny'").fetchone()
    nov = ts("2026-11-01")
    E.build_pools(con, [nov], [3], ["nba"], ["moneyline", "spreads", "any"])
    top = dict(con.execute("SELECT mtype, wallet FROM pools WHERE month=? AND score='pnl' AND scope='all' AND rank=1",
                           (nov,)))
    assert top["moneyline"] == "steady"
    assert top["spreads"] == "late"
    assert top["any"] == "late"


def test_spreads_keep_only_first_pick_per_game(tmp_path):
    con = connect(tmp_path / "s.sqlite")
    expert_tables(con)
    for mth in [ts(f"2026-{m:02d}-01") for m in range(1, 13)]:
        for r, w in enumerate("ab", 1):
            con.execute("INSERT INTO pools VALUES (?,?,?,?,?,?,0,'spreads')", (mth, 1, "pnl", "all", r, w))
            con.execute("INSERT INTO median_bets VALUES (?,?,?,10,'spreads')", (mth, 1, w))
    for i in range(10):
        st = ts(f"2026-{i + 2:02d}-15T20:00:00")
        for line, lead in (("x", 7200), ("y", 3600)):      # two lines of the same game; 'x' fires first
            cid = f"g{i}{line}"
            add_market(con, cid, st, st + 3 * 3600, 1.0, mtype="spreads", event=f"g{i}")
            trade(con, cid, "a", 0, "BUY", 0.5, 100, st - lead - 60)
            trade(con, cid, "b", 0, "BUY", 0.5, 100, st - lead)
            liquid(con, cid, st - 9000)
            taker(con, cid, 0.5, 10, st - lead - 300)
    add_market(con, "jan", ts("2026-01-01T00:00:00"), ts("2026-01-01T03:00:00"), 1.0, mtype="spreads")
    liquid(con, "jan", ts("2025-12-31T20:00:00"))
    con.commit()
    E.build_wallet_market(con)
    B.G.clear()
    B.G.update(B.load_context(con, [1], "spreads"))
    res = B.run_pooldef(((1, "pnl", "all", 50), ("train", "valid", "holdout"), (1.0,), (None,), (2,), (0,), (1,),
                         (None,)))
    p = res[(1, "pnl", "all", 50, 1.0, None, 2, 0, 1, None)]
    test = B.G["test"]
    ev = test.event_id.values[p["mi"]]
    assert len(ev) == len(set(ev)) == 10                       # one pick per game
    assert all(test.condition_id.values[p["mi"]][i].endswith("x") for i in range(len(p)))   # the earliest line
