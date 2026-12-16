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
