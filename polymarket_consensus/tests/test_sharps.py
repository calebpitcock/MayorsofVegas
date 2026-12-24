"""Sharps tracker: separate records per bet type, extra pre-game checks, check log, replay timing."""
import csv
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from pmc import sharps as S
from pmc import tracker as T
from pmc.db import connect


def add(con, cid, mt, status, pnl, src="clob_best_ask"):
    rec = dict(condition_id=cid, mtype=mt, event_id="e" + cid, league="nba", game="Spurs vs Raptors", label="L" + cid,
               other_label="Spurs", side=1, game_start=int(time.time()) - 9000, entry_price=0.5, fee_rate=0.05,
               agree=7, oppose=1, status=status, payout=None if pnl is None else float(pnl > 0), pnl=pnl,
               track=f"sharps_{mt}", price_source=src)
    con.execute(f"INSERT INTO paper_picks ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})", list(rec.values()))


def test_each_bet_type_has_its_own_record(tmp_path, monkeypatch):
    monkeypatch.setattr(S.C, "REPORT_DIR", tmp_path)
    con = connect(tmp_path / "d.sqlite")
    T.ensure_picks_table(con)
    add(con, "a", "moneyline", "settled", 95.0)
    add(con, "b", "moneyline", "settled", 95.0)
    add(con, "c", "spreads", "settled", -100.0)
    add(con, "d", "totals", "settled", 95.0, S.REPLAY_SRC)       # replay: shown, never in the record
    html = S.build_page(con, int(time.time())).read_text()
    part = {mt: html.split(f"<section id='{mt}'>")[1].split("</section>")[0] for mt in ("moneyline", "spreads", "totals")}
    assert "2–0" in part["moneyline"] and "+$190" in part["moneyline"]
    assert "0–1" in part["spreads"] and "−$100" in part["spreads"] and "La" not in part["spreads"]
    assert "0–0" in part["totals"] and "0/200" in part["totals"] and "not in the record: 1–0" in part["totals"]


def test_watch_checks_until_games_start_and_respects_limit():
    t = [0]
    runs = []

    def go(start, limit):
        t[0], runs[:] = 0, []
        def chk():
            runs.append(t[0])
            return [], None, {}, start if start and start > t[0] else None
        return S.watch(600, limit, lambda: t[0], lambda s: t.__setitem__(0, t[0] + s), chk, lambda now: start)[0]

    assert go(1500, 2700) == 3          # 10, 20, 30 min: the check after the start sees no more games
    assert go(4000, 2700) == 4          # capped so it ends before the next hourly run
    assert go(3 * 3600, 2700) == 0      # nothing soon
    assert go(None, 2700) == 0


def test_check_log_records_empty_checks_and_votes(tmp_path):
    ev = dict(counts=(1, 5, 1, 5), labels=["A", "B"], league="nba", game="A vs B", start=1000)
    p = tmp_path / "c.csv"
    S.log_check({"moneyline": [ev], "spreads": []}, 500, "Dec 2026", p)
    S.log_check({"moneyline": []}, 600, "Dec 2026", p)
    rows = list(csv.DictReader(open(p)))
    assert len(rows) == 4
    assert (rows[1]["side"], rows[1]["agree"], rows[1]["against"]) == ("B", "5", "1")


def test_replay_waits_15_min_and_for_game_day():
    tz = ZoneInfo("America/New_York")
    ts = lambda *a: int(datetime(2026, 12, *a, tzinfo=tz).timestamp())
    assert S.replay_time(ts(20, 18, 0), 15, ts(20, 20, 0), tz) == ts(20, 19, 10)
    assert S.replay_time(ts(20, 17, 55), 15, ts(20, 20, 0), tz) == ts(20, 18, 10)
    assert S.replay_time(ts(19, 9, 0), 15, ts(20, 20, 0), tz) == ts(20, 6, 10)


def test_three_sharps_rules_exist():
    r = S.rules()
    assert set(r) == {"moneyline", "spreads", "totals"}
    assert all(x["key"][3] == 200 and x["key"][6:9] == [7, 1, 15] for x in r.values())
