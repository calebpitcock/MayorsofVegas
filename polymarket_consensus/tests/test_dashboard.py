from pmc.dashboard import level_for, result_of, streaks


def test_result_of():
    assert result_of({"payout": 1.0}) == "W"
    assert result_of({"payout": 0.0}) == "L"
    assert result_of({"payout": 0.5}) == "P"
    assert result_of({"payout": None}) is None


def test_streaks():
    assert streaks([]) == (0, 0)
    assert streaks(["W", "W", "L", "W", "W", "W"]) == (3, 3)
    assert streaks(["W", "L", "L"]) == (-2, 1)
    assert streaks(["W", "W", "P", "W"]) == (3, 3)     # a push (50-50 refund) neither breaks nor ends a run


def test_levels():
    assert level_for(0)[0][1] == "Tryouts" and level_for(0)[1][0] == 10
    assert level_for(25)[0][1] == "Starter"
    assert level_for(250)[0][1] == "Hall of Fame" and level_for(250)[1] is None


def test_bet_labels():
    from pmc.tracker import labels
    sp, g = labels("spreads", "Spread: Knicks (-4.5)", '["Knicks", "Hornets"]', '{"line": -4.5}')
    assert sp == ["Knicks −4.5", "Hornets +4.5"] and g == "Knicks vs Hornets"
    to, g = labels("totals", "Knicks vs. Hornets: O/U 208.5", '["Over", "Under"]', '{"line": 208.5}')
    assert to == ["Over 208.5", "Under 208.5"] and g == "Knicks vs Hornets"
    ml, g = labels("moneyline", "Knicks vs. Hornets", '["Knicks", "Hornets"]', "{}")
    assert ml == ["Knicks", "Hornets"] and g == "Knicks vs Hornets"


def test_page_builds_with_todays_picks_of_every_kind(tmp_path):
    """Regression (2026-12-15): the page crashed whenever today had a pick, so live picks were never saved."""
    import time as _t
    from pmc import tracker as T
    from pmc import dashboard as D
    from pmc.db import connect
    con = connect(tmp_path / "d.sqlite")
    T.ensure_picks_table(con)
    now = int(_t.time())
    rows = [("main", "c1", "moneyline", "open", 0.55), ("main", "c2", "spreads", "skipped_price_band", 0.95),
            ("main", "c3", "spreads", "open", 0.5), ("sharps_totals", "c4", "totals", "settled", 0.48)]
    for track, cid, mt, st, price in rows:
        con.execute("""INSERT INTO paper_picks (track, condition_id, mtype, event_id, league, game, label, other_label,
            side, game_start, t_signal, t_detected, entry_price, fee_rate, agree, oppose, status, payout, pnl)
            VALUES (?,?,?,?,'nba','A vs B','A','B',0,?,?,?,?,0,5,0,?,?,?)""",
                    (track, cid, mt, "g1" if mt == "spreads" else cid, now + 3600, now - 600, now, price, st,
                     1.0 if st == "settled" else None, 108.0 if st == "settled" else None))
    appr = {"moneyline": {"key": [6, "roi", "all", 200, 0.5, None, 5, 1, 1, [0.1, 0.9]]},
            "spreads": {"key": [3, "pnl@any", "all", 25, 1.0, 24, 2, 2, 15, None]}}
    exps = [dict(id="sharps_totals", label="Sharps", mtype="totals", list="sharps",
                 key=[3, "clv", "all", 200, 0.5, None, 7, 1, 15, None])]
    out = D.build(con, appr, now, None, exps)
    page = out.read_text()
    assert "TAKE" in page and "Experimental" in page
