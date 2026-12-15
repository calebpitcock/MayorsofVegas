"""Spread / over-under line rules (audit 2026-12-14): pre-game liquidity, gating, price age, data checks, tracker."""
import json
import time

import numpy as np

from pmc import backtest as B
from pmc import experts as E
from pmc import tracker as T
from pmc.db import connect
from pmc.lines import build_line_liquidity, gate_series, liquidity_time
from tests.test_pipeline_leaks import add_market, expert_tables, liquid, taker, trade, ts


def spread_db(path, games, wallets="ab"):
    """Pools: wallets a, b are spread experts every month of 2026. games: list of dicts with line setups."""
    con = connect(path)
    expert_tables(con)
    for mth in [ts(f"2026-{m:02d}-01") for m in range(1, 13)]:
        for r, w in enumerate(wallets, 1):
            con.execute("INSERT INTO pools VALUES (?,?,?,?,?,?,0,'spreads')", (mth, 1, "pnl", "all", r, w))
            con.execute("INSERT INTO median_bets VALUES (?,?,?,10,'spreads')", (mth, 1, w))
    add_market(con, "jan", ts("2026-01-01T00:00:00"), ts("2026-01-01T03:00:00"), 1.0, mtype="spreads")
    liquid(con, "jan", ts("2025-12-31T20:00:00"))
    for i in range(10):
        st = ts(f"2026-{i + 2:02d}-15T20:00:00")
        for g in games:
            cid = f"g{i}{g['name']}"
            add_market(con, cid, st, st + 3 * 3600, 1.0, mtype="spreads", event=f"g{i}")
            trade(con, cid, "a", 0, "BUY", 0.5, 100, st - g["fire"] - 60)
            trade(con, cid, "b", 0, "BUY", 0.5, 100, st - g["fire"])
            if g.get("liq") is not None:
                liquid(con, cid, st - g["liq"])
            for lead, price in g.get("prices", ()):
                taker(con, cid, price, 10, st - lead)
    con.commit()
    E.build_wallet_market(con)
    B.G.clear()
    B.G.update(B.load_context(con, [1], "spreads"))
    return con


def run(band=None, d=1):
    res = B.run_pooldef(((1, "pnl", "all", 50), ("train", "valid", "holdout"), (1.0,), (None,), (2,), (0,), (d,),
                         (band,)))
    return res.get((1, "pnl", "all", 50, 1.0, None, 2, 0, d, band), np.array([], dtype=B.PICK_DTYPE))


def test_liquidity_time_uses_only_pregame_trades():
    rows = [(100, 0.5, 1000), (200, 0.5, 2000), (300, 0.5, 10 ** 6)]
    assert liquidity_time(rows, start=250, min_usd=1500) == (1500.0, 200)
    assert liquidity_time(rows, start=150, min_usd=1500) == (500.0, None)     # in-game trades never count


def test_gate_restamps_state_at_liquidity_time():
    s = [(10, "A"), (20, "B"), (40, "C")]
    assert gate_series(s, 30) == [(30, "B"), (40, "C")]
    assert gate_series(s, 20) == [(20, "B"), (40, "C")]
    assert gate_series(s, 5) == s
    assert gate_series(s, None) == s


def test_signal_before_line_is_liquid_fires_only_when_liquid(tmp_path):
    # experts agree 2h before the game; the line only reaches $2,000 of trading 1h before: fire at -1h, not -2h
    spread_db(tmp_path / "a.sqlite", [dict(name="x", fire=7200, liq=3600, prices=[(3500, 0.5)])])
    p = run()
    test = B.G["test"]
    assert len(p) == 10
    assert np.all(p["t_fire"] == test.game_start.values[p["mi"]] - 3600)


def test_first_line_out_of_band_second_line_in_band_takes_second(tmp_path):
    spread_db(tmp_path / "b.sqlite", [dict(name="x", fire=7200, liq=9000, prices=[(7300, 0.95)]),
                                     dict(name="y", fire=3600, liq=9000, prices=[(3700, 0.50)])])
    p = run(band=(0.1, 0.9))
    test = B.G["test"]
    assert len(p) == 10
    assert all(c.endswith("y") for c in test.condition_id.values[p["mi"]])
    assert np.all(p["price"] == 0.5)
    q = run()                       # without the band, the first line (x) is the pick
    assert all(c.endswith("x") for c in B.G["test"].condition_id.values[q["mi"]])


def test_stale_price_rejected_for_lines(tmp_path):
    # last aggressor price 20 min before entry: too old for a spread/total line (limit 15 min)
    spread_db(tmp_path / "d.sqlite", [dict(name="x", fire=3600, liq=9000, prices=[(3600 + 1200 - 60, 0.5)])])
    assert len(run()) == 0
    spread_db(tmp_path / "d2.sqlite", [dict(name="x", fire=3600, liq=9000, prices=[(3600 + 600 - 60, 0.5)])])
    assert len(run()) == 10


def test_closed_soon_after_start_or_missing_line_excluded(tmp_path):
    con = connect(tmp_path / "f.sqlite")
    st = ts("2026-10-01T20:00:00")
    add_market(con, "early", st, st + 600, 1.0, mtype="spreads")          # closed 10 min after "start"
    add_market(con, "noline", st, st + 3 * 3600, 1.0, mtype="totals")
    add_market(con, "good", st, st + 3 * 3600, 1.0, mtype="totals")
    con.execute("UPDATE markets SET raw='{}' WHERE condition_id='noline'")
    for cid in ("early", "noline", "good"):
        liquid(con, cid, st - 3600)
    con.commit()
    build_line_liquidity(con)
    ok = dict(con.execute("SELECT condition_id, ok FROM line_liquidity"))
    assert ok == {"early": 0, "noline": 0, "good": 1}


def test_any_ranking_ignores_lines_resolved_after_month_start(tmp_path, monkeypatch):
    monkeypatch.setattr(E.C, "MIN_RESOLVED_MARKETS", 20)
    from tests.test_pipeline_leaks import build_db
    con = build_db(tmp_path)
    st = ts("2026-11-01T22:00:00")              # a spread line resolving Nov 2 where 'late' wins enormously
    add_market(con, "sp_nov", st, st + 3 * 3600, 0.0, mtype="spreads", event="nov_big")
    trade(con, "sp_nov", "late", 1, "BUY", 0.1, 10 ** 6, st - 3600)
    liquid(con, "sp_nov", st - 7200)
    con.commit()
    E.build_wallet_market(con)
    nov, dec = ts("2026-11-01"), ts("2026-12-01")
    E.build_pools(con, [nov, dec], [3], ["nba"], ["any"])
    top = dict(con.execute("SELECT month, wallet FROM pools WHERE mtype='any' AND score='pnl' AND scope='all' "
                           "AND rank=1"))
    assert top[nov] == "steady" and top[dec] == "late"


def test_markets_downloaded_before_close_are_repulled(tmp_path):
    con = connect(tmp_path / "e.sqlite")
    st = ts("2026-10-01T20:00:00")
    add_market(con, "fresh", st, st + 3 * 3600, 1.0)
    add_market(con, "stale", st, st + 3 * 3600, 1.0)
    con.execute("UPDATE pull_state SET pulled_at=? WHERE condition_id='fresh'", (st + 5 * 3600,))
    con.execute("UPDATE pull_state SET pulled_at=? WHERE condition_id='stale'", (st + 600,))
    con.commit()
    assert [r[0] for r in T.stale_markets(con)] == ["stale"]


def test_spread_label_sign_comes_from_question():
    labs, game = T.labels("spreads", "Spread: Thunder (-2.5)", '["Thunder", "Jazz"]', '{"line": 2.5}')
    assert labs == ["Thunder −2.5", "Jazz +2.5"] and game == "Thunder vs Jazz"
    labs, _ = T.labels("spreads", "Spread: Miami (OH) RedHawks (-4.5)", '["Miami (OH) RedHawks", "Toledo"]',
                       '{"line": -4.5}')
    assert labs == ["Miami (OH) RedHawks −4.5", "Toledo +4.5"]
    labs, _ = T.labels("totals", "Knicks vs. Hornets: O/U 208.5", '["Over", "Under"]', '{"line": 208.5}')
    assert labs == ["Over 208.5", "Under 208.5"]


def test_tracker_skipped_line_does_not_lock_the_game(tmp_path, monkeypatch):
    """Line x fires first but its price is out of range; line y fires too and is in range: y is picked.
    The skipped x is logged once; next run nothing new is logged."""
    now = int(time.time())
    start = now + 3 * 3600
    month = __import__("pmc.timeutil", fromlist=["month_start"]).month_start(now)
    con = connect(tmp_path / "live.sqlite")
    for cid in ("x", "y"):
        add_market(con, cid, start, None, 0.5, mtype="spreads", event="g")
        con.execute("UPDATE markets SET payout0=NULL, payout1=NULL, closed=0, outcomes='[\"A\",\"B\"]', "
                    "question='Spread: A (-1.5)' WHERE condition_id=?", (cid,))
        trade(con, cid, "a", 0, "BUY", 0.5, 100, now - 3600)
        trade(con, cid, "b", 0, "BUY", 0.5, 100, now - 1800 if cid == "x" else now - 1200)
        liquid(con, cid, now - 7200)
    con.commit()
    build_line_liquidity(con, now=now)
    state = tmp_path / "state"
    state.mkdir()
    key = [1, "pnl", "all", 50, 1.0, None, 2, 0, 1, [0.1, 0.9]]
    json.dump(dict(mtype="spreads", key=key, params={}, expect=None, verdict=None),
              open(state / "approved_spreads.json", "w"))
    json.dump(dict(built_at=now, months={str(month): {"spreads": dict(pool={"all": ["a", "b"]},
                                                                      med={"a": 10, "b": 10})}}),
              open(state / "experts.json", "w"))
    monkeypatch.setattr(T, "STATE", state)
    monkeypatch.setattr(T, "PICKS_CSV", state / "paper_picks.csv")
    monkeypatch.setattr(T, "SNAPSHOT", state / "experts.json")
    monkeypatch.setattr(T, "connect", lambda path=None: con)
    monkeypatch.setattr(T, "EXPERIMENTS", state / "experiments.json")
    monkeypatch.setattr(T, "refresh", lambda con, now, types, day_end=None: [("x", "tx0", "tx1", "spreads"),
                                                                              ("y", "ty0", "ty1", "spreads")])
    monkeypatch.setattr(T, "best_ask", lambda tok: {"tx0": 0.95, "ty0": 0.52}[tok])
    monkeypatch.setattr(T.dashboard, "build", lambda *a, **k: None)
    _, new, _, _, _ = T.run(log_picks=True)
    assert [(r["condition_id"], r["status"]) for r in new] == [("x", "skipped_price_band"), ("y", "open")]
    _, new2, _, _, _ = T.run(log_picks=True)
    assert new2 == []
    # an experimental track with its own expert list picks the same game independently of the main rule
    exp_key = [1, "pnl", "all", 50, 1.0, None, 2, 0, 1, None]
    json.dump([dict(id="sharps_spreads", label="Sharps", mtype="spreads", list="sharps", key=exp_key)],
              open(state / "experiments.json", "w"))
    snap = json.load(open(state / "experts.json"))
    snap["months"][str(month)]["sharps_spreads"] = dict(pool={"all": ["a", "b"]}, med={"a": 10, "b": 10})
    json.dump(snap, open(state / "experts.json", "w"))
    _, new3, _, _, xb = T.run(log_picks=True)
    assert [(r["track"], r["condition_id"], r["status"]) for r in new3] == [("sharps_spreads", "x", "open")]
    assert len(xb["sharps_spreads"]) == 1
    tracks = sorted(r[0] for r in con.execute("SELECT track FROM paper_picks"))
    assert tracks == ["main", "main", "sharps_spreads"]


def test_db_liquidity_ignores_trades_at_or_after_start(tmp_path):
    con = connect(tmp_path / "h.sqlite")
    st = ts("2026-10-01T20:00:00")
    add_market(con, "l", st, st + 3 * 3600, 1.0, mtype="totals")
    liquid(con, "l", st - 60, usd=1500)
    liquid(con, "l", st, usd=10_000)                 # at the start second: in-game
    con.commit()
    build_line_liquidity(con)
    assert con.execute("SELECT prestart_usd, t_liq, ok FROM line_liquidity").fetchone() == (1500.0, None, 0)


def test_early_over_is_not_dropped_when_the_game_closed_normally(tmp_path):
    con = connect(tmp_path / "o.sqlite")
    st = ts("2026-10-01T20:00:00")
    add_market(con, "ml", st, st + 3 * 3600, 1.0, event="g")                   # game result 3 h after start
    add_market(con, "over", st, st + 1800, 1.0, mtype="totals", event="g")     # low total hit after 30 min
    liquid(con, "over", st - 3600)
    con.commit()
    build_line_liquidity(con)
    assert con.execute("SELECT ok FROM line_liquidity WHERE condition_id='over'").fetchone()[0] == 1


def test_stricter_price_check_needs_a_trade_after_the_signal(tmp_path):
    # the only fresh price is 5 min BEFORE the signal: default accepts it, the stricter check skips the pick
    spread_db(tmp_path / "p.sqlite", [dict(name="x", fire=3600, liq=9000, prices=[(3900, 0.5)])])
    assert len(run()) == 10
    res = B.run_pooldef(((1, "pnl", "all", 50), ("train", "valid", "holdout"), (1.0,), (None,), (2,), (0,), (1,),
                         (None,), 0.0, True))
    assert not res


def test_your_rule_one_list_takes_both_fade_split_skips():
    def ev(cid, fire, quals, counts=(0, 0, 0, 0), names=("over", "under")):
        return dict(cid=cid, mt="totals", event="g", start=10_000, fire=fire, quals=quals, counts=counts,
                    labels=[n.title() for n in names], names=list(names))
    qs = [("s1", 0, 0), ("s2", 0, 0), ("x", 1, 0)]          # sharps: 2 on Over, 1 on Under
    qr = [("r1", 0, 0), ("s1", 0, 0)]                        # return: 2 on Over (s1 is in both lists)
    f = T.combo_eval([ev("l1", (100, 0, 2, 1), qs)], [ev("l1", (300, 0, 2, 0), qr)])
    assert f["why"] == "fade" and f["fire"] == (300, 1, 1, 3)   # later signal, other side; fading 3 (deduped)
    # different lines of the same game, both on Over -> still a fade, on the line that qualified second
    f = T.combo_eval([ev("l1", (100, 0, 2, 1), qs), ev("l2", None, [])], [ev("l1", None, []), ev("l2", (300, 0, 2, 0), qr)])
    assert f["why"] == "fade" and f["cid"] == "l2" and f["fire"][1] == 1
    # Over on one line vs Under on another line -> split, no pick
    f = T.combo_eval([ev("l1", (100, 0, 2, 1), qs)], [ev("l2", (300, 1, 2, 0), qr)])
    assert f["why"] == "split" and f["fire"][0] == 300
    # same team "a" even when the outcome order differs between lines -> fade, take "b" on the later line
    f = T.combo_eval([ev("l1", (100, 0, 2, 0), qs, names=("a", "b"))], [ev("l2", (200, 1, 2, 0), qr, names=("b", "a"))])
    assert f["why"] == "fade" and f["cid"] == "l2" and f["names"][f["fire"][1]] == "b"
    f = T.combo_eval([ev("l1", None, qs)], [ev("l1", (300, 1, 2, 0), qr)])
    assert f["why"] == "return" and f["fire"] == (300, 1, 2, 0)
    assert T.combo_eval([ev("l1", None, qs)], [ev("l1", None, qr)])["fire"] is None


def test_tracker_your_rule_decides_near_tipoff(tmp_path, monkeypatch):
    now = int(time.time())
    month = __import__("pmc.timeutil", fromlist=["month_start"]).month_start(now)
    con = connect(tmp_path / "live.sqlite")
    games = {"one": (now + 1800, {"a": 0, "b": 0}), "both": (now + 1800, {"a": 0, "b": 0, "c": 0, "d": 0}),
             "split": (now + 1800, {"a": 0, "b": 0, "c": 1, "d": 1}), "later": (now + 3 * 3600, {"a": 0, "b": 0})}
    for cid, (start, pos) in games.items():
        add_market(con, cid, start, None, 0.5, event=cid)
        con.execute("UPDATE markets SET payout0=NULL, payout1=NULL, closed=0, outcomes='[\"A\",\"B\"]', "
                    "question='A vs. B' WHERE condition_id=?", (cid,))
        for w, side in pos.items():
            trade(con, cid, w, side, "BUY", 0.5, 100, now - 3600)
    con.commit()
    state = tmp_path / "state"
    state.mkdir()
    key = [1, "x", "all", 50, 1.0, None, 2, 0, 1, None]
    exps = [dict(id="mine", label="Your rule", mtype="moneyline", list="combo", legs=["sh", "rt"], key=key),
            dict(id="sh", label="Sharps", mtype="moneyline", list="sharps", key=key),
            dict(id="rt", label="Return", mtype="moneyline", list="roi", key=key)]
    json.dump(exps, open(state / "experiments.json", "w"))
    pools = {"sh": dict(pool={"all": ["a", "b"]}, med={w: 10 for w in "ab"}),
             "rt": dict(pool={"all": ["c", "d"]}, med={w: 10 for w in "cd"})}
    json.dump(dict(built_at=now, months={str(month): pools}), open(state / "experts.json", "w"))
    for k, v in dict(STATE=state, PICKS_CSV=state / "paper_picks.csv", SNAPSHOT=state / "experts.json",
                     EXPERIMENTS=state / "experiments.json").items():
        monkeypatch.setattr(T, k, v)
    monkeypatch.setattr(T, "connect", lambda path=None: con)
    monkeypatch.setattr(T, "refresh", lambda con, now, types, day_end=None: [(c, c + "0", c + "1", "moneyline")
                                                                              for c in games])
    monkeypatch.setattr(T, "best_ask", lambda tok: 0.5)
    monkeypatch.setattr(T.dashboard, "build", lambda *a, **k: None)
    _, new, _, _, xb = T.run(log_picks=True)
    mine = {(r["condition_id"], r["why"], r["status"], r["side"]) for r in new if r["track"] == "mine"}
    assert mine == {("one", "sharps", "open", 0), ("both", "fade", "open", 1), ("split", "split", "skipped_split", 0)}
    assert any(e["cid"] == "later" and e["fire"] for e in xb["mine"])     # fired, but not locked 3 h before tip-off
