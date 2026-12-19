"""Add a past day's picks after the fact, for every rule on the page (main, single lists, your rule), when the
hourly check missed them (bug, signal between checks, track added later). Read-only, paper only.

Each added pick is marked price_source='backfill_last_trade': its price is the last trade on that side at the
moment the pick would have been taken (signal + the rule's wait; for "your rule", the last hourly check
<=65 min before tip-off), not a live best ask. Picks already in paper_picks.csv are left alone.

  python -m pmc.backfill 2026-12-14            (Eastern date; pulls that day's games into a scratch DB)
"""
import argparse
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config as C
from . import tracker as T
from .core import bet_pnl
from .db import connect
from .fetch import pull_markets_trades, scan_events
from .lines import LINE_TYPES, build_line_liquidity
from .timeutil import iso

SRC = "backfill_last_trade"


def pull_day(con, day0, day1, leagues=None):
    for lg in (leagues or C.LEAGUES):
        scan_events(con, lg, iso(day0 - 86400), iso(day1 + 86400), closed="true", min_volume=False)
        scan_events(con, lg, iso(day0 - 86400), iso(day1 + 86400), closed="false")
    rows = con.execute("""SELECT condition_id, token0, token1, market_type, volume FROM markets
        WHERE game_start >= ? AND game_start < ?""", (day0, day1)).fetchall()
    rows = [r for r in rows if r[3] == "moneyline" or (r[4] or 0) >= C.LINE_MIN_PRESTART_USD]
    pull_markets_trades(con, [r[:3] for r in rows], quiet=True, kinds=("all",))
    lines = [r[:3] for r in rows if r[3] in LINE_TYPES]
    pull_markets_trades(con, lines, quiet=True, kinds=("taker",))
    build_line_liquidity(con, [r[0] for r in lines])
    return [(r[0], r[3]) for r in rows]


def last_price(con, cid, side, t):
    r = con.execute("""SELECT outcome_index, price FROM trades WHERE condition_id=? AND ts<=?
        ORDER BY ts DESC LIMIT 1""", (cid, t)).fetchone()
    return None if r is None else (r[1] if r[0] == side else 1 - r[1])


def decide_t(start, tz):
    """The hourly check (at :07) that locks 'your rule': the first one within DECIDE_SEC of tip-off."""
    t = start - T.DECIDE_SEC
    d = int(datetime.fromtimestamp(t, tz).replace(minute=7, second=0).timestamp())
    return d if d >= t else d + 3600


def day_picks(con, markets, snap, tz, day1):
    """Yield (track, ev, t_entry, band) for every pick each rule would have taken that day."""
    by_game = {}
    for cid, mt in markets:
        st = con.execute("SELECT game_start FROM markets WHERE condition_id=?", (cid,)).fetchone()[0]
        by_game.setdefault((st, mt), []).append(cid)
    exps = T.load_experiments()
    rules = [("main", mt, a["key"], None) for mt, a in T.load_approved().items()]
    rules += [(x["id"], x["mtype"], x["key"], x["id"]) for x in exps if x.get("list") != "combo"]
    for track, mt, key, pk in rules:
        evs = [e for e in (T.evaluate(con, c, key, day1, snap, mt, pool_key=pk)
                           for (st, m), cids in by_game.items() if m == mt for c in cids) if e]
        games = {}
        for e in evs:
            if e["fire"]:
                games.setdefault(e["event"], []).append(e)
        for cands in games.values():
            for e in sorted(cands, key=lambda e: e["fire"][0]):     # first line that fired and is buyable
                tau = e["fire"][0] + key[8] * 60
                if tau >= e["start"]:
                    break
                p = last_price(con, e["cid"], e["fire"][1], tau)
                if p is not None and (not key[9] or key[9][0] <= p <= key[9][1]):
                    yield track, e, tau, p
                    break
    for x in (x for x in exps if x.get("list") == "combo"):
        legs = {pk: next(y for y in exps if y["id"] == pk) for pk in x["legs"]}
        for (st, mt), cids in by_game.items():
            if mt != x["mtype"]:
                continue
            now = decide_t(st, tz)
            ev2 = [[e for e in (T.evaluate(con, c, legs[pk]["key"], now, snap, mt, pool_key=pk) for c in cids) if e]
                   for pk in x["legs"]]
            for e in T.combo_games(*ev2):
                if not e["fire"] or e["fire"][0] + x["key"][8] * 60 > now:
                    continue
                yield x["id"], e, now, None if e["why"] == "split" else last_price(con, e["cid"], e["fire"][1], now)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date", help="Eastern date YYYY-MM-DD")
    ap.add_argument("--db", default=str(C.DATA_DIR / "backfill.sqlite"))
    a = ap.parse_args()
    tz = ZoneInfo(C.TRACK_TZ)
    day0 = int(datetime.fromisoformat(a.date).replace(tzinfo=tz).timestamp())
    day1 = day0 + 86400
    con = connect(a.db)
    markets = pull_day(con, day0, day1)
    snap, stale = T.load_snapshot(day0 + 43200)
    pc = connect(":memory:")
    T.load_picks(pc)
    have = {(r[0], r[1]) for r in pc.execute("SELECT track, condition_id FROM paper_picks")}
    locked = {(r[0], r[1], r[2]) for r in pc.execute(
        "SELECT track, event_id, mtype FROM paper_picks WHERE status IN ('open', 'settled')")}
    added = []
    for track, ev, t, price in day_picks(con, markets, snap, tz, day1):
        if (track, ev["cid"]) in have or (track, ev["event"], ev["mt"]) in locked:
            continue
        split = ev.get("why") == "split"
        rec = T.pick_record(ev, t, price, SRC, "skipped_split" if split else "settled", stale)
        rec.update(track=track, why=ev.get("why"))
        if not split:
            pay = con.execute("SELECT payout0, payout1 FROM markets WHERE condition_id=?", (ev["cid"],)).fetchone()
            pay = pay[ev["fire"][1]]
            if pay is None:
                continue                      # not settled yet: leave it for another day
            rec.update(payout=pay, pnl=bet_pnl(price, pay, rec["fee_rate"], C.STAKE), settled_at=day1)
        pc.execute(f"INSERT INTO paper_picks ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})", list(rec.values()))
        added.append(rec)
        res = "no pick (split)" if split else f"{100 * price:.0f}c -> {'WON' if rec['payout'] == 1 else 'LOST'} {rec['pnl']:+.0f}"
        print(f"{track:18} {T.TYPE_NAME[ev['mt']]:11} {rec['label'][:24]:24} {ev['game'][:32]:32} {res}")
    pc.commit()
    T.save_picks(pc)
    print(f"{len(added)} picks added to {T.PICKS_CSV}")


if __name__ == "__main__":
    main()
