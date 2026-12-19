"""Leaderboard tracker: list format, vote counting with the $100 floor, and the page with real-shaped picks."""
import time

from pmc import leaderboard as L
from pmc import tracker as T
from pmc.core import sweep_market, counts_at, first_fire
from pmc.db import connect


def board(n=10, med=1000.0):
    return [dict(rank=i + 1, wallet=f"0x{i:040x}", name=f"b{i}", pnl=1e5 - i, med=med) for i in range(n)]


def test_snapshot_same_list_both_months():
    now = int(time.time())
    snap = L.snapshot_for(board(), now)
    assert len(snap) == 2
    for mo in snap.values():
        assert set(mo) == set(L.TRACKS.values())
        assert len(mo["lb50_moneyline"]["pool"]["all"]) == 10


def test_bot_sized_usual_bet_needs_100_dollars():
    """A wallet whose usual bet is $12 counts only from a $100 position, not from $6."""
    b = board(1, med=12.0)
    now = int(time.time())
    snap = L.snapshot_for(b, now)
    w = b[0]["wallet"]
    pools = {mo: set(v["lb50_moneyline"]["pool"]["all"]) for mo, v in snap.items()}
    med = {mo: v["lb50_moneyline"]["med"] for mo, v in snap.items()}
    start = now + 3600
    small = sweep_market([(now - 60, w, 20.0, 0.5)], start, pools, med, (L.Y,))[L.Y]   # 20 shares at 50c = $10
    big = sweep_market([(now - 60, w, 300.0, 0.5)], start, pools, med, (L.Y,))[L.Y]    # $150
    assert small[-1][1] == [] and len(big[-1][1]) == 1


def test_rule_is_7_for_at_most_2_against():
    q7_2 = [(f"a{i}", 0, 0) for i in range(7)] + [("x", 1, 0), ("y", 1, 0)]
    q7_3 = q7_2 + [("z", 1, 0)]
    assert first_fire([(1, q7_2)], 10, None, L.K, L.M) == (1, 0, 7, 2)
    assert first_fire([(1, q7_3)], 10, None, L.K, L.M) is None
    assert first_fire([(1, q7_2[:6] + q7_2[7:])], 10, None, L.K, L.M) is None


def test_page_builds_with_picks(tmp_path, monkeypatch):
    monkeypatch.setattr(L.C, "REPORT_DIR", tmp_path)
    con = connect(tmp_path / "d.sqlite")
    T.ensure_picks_table(con)
    now = int(time.time())
    rows = [("c1", "moneyline", "open", None, None), ("c2", "totals", "settled", 1.0, 89.0),
            ("c3", "spreads", "settled", 0.0, -100.0)]
    for cid, mt, st, pay, pnl in rows:
        rec = dict(condition_id=cid, mtype=mt, event_id="e" + cid, league="nba", game="Spurs vs Raptors",
                   label="Raptors", other_label="Spurs", side=1, game_start=now + 1800, t_detected=now,
                   entry_price=0.52, fee_rate=0.05, agree=8, oppose=1, status=st, payout=pay, pnl=pnl,
                   agree_now=8, oppose_now=3, track=L.TRACKS[mt], price_source="clob_best_ask")
        con.execute(f"INSERT INTO paper_picks ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})",
                    list(rec.values()))
    out = L.build_page(con, now, board(3))
    html = out.read_text()
    assert "Top 50 Leaderboard" in html and "TAKE <b>Raptors</b>" in html
    assert "picks lock when they fire" in html and "1–1" in html


def test_soccer_yes_no_labels():
    raw = '{"groupItemTitle": "Liverpool FC"}'
    labs, game = T.labels("moneyline", "Will Liverpool FC win on 2026-12-19?", '["Yes", "No"]', raw)
    assert labs == ["Liverpool FC to win", "Liverpool FC not to win"]
    labs, game = T.labels("moneyline", "Will Liverpool FC vs. Tottenham Hotspur FC end in a draw?", '["Yes", "No"]',
                          '{"groupItemTitle": "Draw (Liverpool FC vs. Tottenham Hotspur FC)"}')
    assert labs == ["Draw", "No draw"] and game == "Liverpool FC vs Tottenham Hotspur FC"
    assert T.labels("moneyline", "Bruins vs. Devils", '["Bruins", "Devils"]', "{}") == (["Bruins", "Devils"],
                                                                                         "Bruins vs Devils")


def test_event_game_from_sibling(tmp_path):
    con = connect(tmp_path / "g.sqlite")
    con.execute("INSERT INTO markets (condition_id, event_id, question) VALUES ('t', 'e1', "
                "'Liverpool FC vs. Tottenham Hotspur FC: O/U 2.5')")
    assert T.event_game(con, "e1") == "Liverpool FC vs Tottenham Hotspur FC"
    assert T.event_game(con, "nope") is None


def test_replayed_picks_kept_out_of_record(tmp_path, monkeypatch):
    monkeypatch.setattr(L.C, "REPORT_DIR", tmp_path)
    con = connect(tmp_path / "d.sqlite")
    T.ensure_picks_table(con)
    now = int(time.time())
    for cid, src, pay, pnl in [("c1", "clob_best_ask", 0.0, -100.0), ("c2", L.REPLAY_SRC, 1.0, 90.0),
                               ("c3", L.REPLAY_SRC, 1.0, 90.0)]:
        rec = dict(condition_id=cid, mtype="moneyline", event_id="e" + cid, league="epl", game="A vs B",
                   label="A to win", other_label="A not to win", side=0, game_start=now - 86400, t_detected=now,
                   entry_price=0.5, fee_rate=0.05, agree=7, oppose=0, status="settled", payout=pay, pnl=pnl,
                   track=L.TRACKS["moneyline"], price_source=src)
        con.execute(f"INSERT INTO paper_picks ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})",
                    list(rec.values()))
    html = L.build_page(con, now).read_text()
    assert "0–1" in html                                   # record: the live loss only
    assert "Replayed past days" in html and "2–0" in html  # replays shown apart


def test_check_time_uses_schedule_of_the_day():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    ts = lambda *a: int(datetime(*a, tzinfo=tz).timestamp())
    # Dec 19 (10 AM schedule): a 7:30 AM kickoff can't be caught
    assert L.check_time(ts(2026, 12, 19, 2, 0), ts(2026, 12, 19, 7, 30), tz) >= ts(2026, 12, 19, 7, 30)
    # Dec 20 on (6 AM schedule): caught at 6:10
    assert L.check_time(ts(2026, 12, 20, 2, 0), ts(2026, 12, 20, 7, 30), tz) == ts(2026, 12, 20, 6, 10)
