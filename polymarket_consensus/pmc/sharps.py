"""Sharps tracker: follow the 200 bettors with the best prices ("sharps"); read-only, paper money only.

  python -m pmc.sharps run                  # one check: flag picks, settle, save, rebuild the page
  python -m pmc.sharps watch                # extra checks every 10 min while a game starts soon (max ~45 min)
  python -m pmc.sharps today                # same view, nothing saved
  python -m pmc.sharps dashboard            # rebuild the page from saved picks (no API calls)
  python -m pmc.sharps replay 2026-12-15 .. # past days, marked and never counted in the record

Game winners, spreads and over/unders are three separate trackers on one page: each has its own list of 200 sharps,
its own picks and its own record. Nothing is added up across them. The rule (key) of each comes from
tracker_state/experiments.json: 7+ agree, at most 1 against, taken 15 min after the signal.

Kept apart from the other trackers: own picks file, own scratch database, own page. Every check is also written to
tracker_state/sharps_checks.csv, so a missed pick can be explained later (did the check run? what were the counts?).
"""
import argparse
import csv
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config as C
from . import dashboard as D
from . import tracker as T
from .backfill import last_price, pull_day
from .core import bet_pnl
from .db import connect
from .report import line_chart
from .timeutil import iso, month_label

PICKS = T.STATE / "sharps_picks.csv"
CHECKS = T.STATE / "sharps_checks.csv"
LIVE_DB = C.DATA_DIR / "sharps_live.sqlite"
PAGE_OUT = "sharps.html"
REPLAY_SRC = "replay_last_trade"
FIRST_HOUR = 6                # hourly job: 6 AM-11 PM Eastern
STEP_SEC = 600                # extra checks: every 10 min ...
SOON_SEC = 75 * 60            # ... while a game starts within this time ...
WATCH_MAX_SEC = 45 * 60       # ... and stop before the next hourly run
LOG_MIN = 3                   # log a game's votes once this many agree
CHECK_COLS = ["checked_at", "list_month", "bet_type", "league", "game", "side", "agree", "against", "game_start"]


def rules():
    """{bet type: experiment} for the three sharps tracks."""
    return {x["mtype"]: x for x in T.load_experiments() if x.get("list") == "sharps"}


def leading(ev):
    """(side, agree, against) of the side with more sharps."""
    a0, a1, n0, n1 = ev["counts"]
    return (0, a0, n1) if a0 >= a1 else (1, a1, n0)


# ------------------------------------------------------------------ checks


def log_check(boards, now, list_month, path=None):
    """Append one 'check ran' row per bet type, plus the votes of every game with LOG_MIN+ on one side."""
    path = path or CHECKS
    fresh = not path.exists()
    with open(path, "a", newline="") as fh:
        wr = csv.writer(fh)
        if fresh:
            wr.writerow(CHECK_COLS)
        for mt, board in boards.items():
            wr.writerow([iso(now), list_month, mt, "", f"({len(board)} games checked)", "", "", "", ""])
            for ev in board:
                s, on, vs = leading(ev)
                if on >= LOG_MIN:
                    wr.writerow([iso(now), list_month, mt, ev["league"], ev["game"], ev["labels"][s], on, vs,
                                 iso(ev["start"])])


def check(log_picks=True, day_end=None):
    """One check. Returns (new picks, page, boards, next game start or None)."""
    con = connect(None if os.environ.get("PMC_DB") else LIVE_DB)
    T.load_picks(con, PICKS)
    now = int(time.time())
    snap, stale = T.load_snapshot(now)
    games = T.refresh(con, now, list(C.MARKET_TYPES), day_end)
    tok = {cid: (t0, t1) for cid, t0, t1, _ in games}
    new, boards = [], {}
    for mt, x in rules().items():
        ev = [e for e in (T.evaluate(con, cid, x["key"], now, snap, mt, pool_key=x["id"])
                          for cid, _, _, t in games if t == mt) if e]
        boards[mt] = T.per_game(ev)
        new += T.log_rule_picks(con, x["id"], {mt: x["key"]}, ev, tok, now, stale, log_picks)
    T.settle(con, now)
    if log_picks:
        T.save_picks(con, PICKS)
        log_check(boards, now, month_label(stale or max(snap)))
    page = build_page(con, now, boards, stale)
    start = con.execute("SELECT MIN(game_start) FROM markets WHERE closed=0 AND game_start>?", (now,)).fetchone()[0]
    con.close()
    return new, page, boards, start


def watch(step=STEP_SEC, limit=WATCH_MAX_SEC, clock=time.time, sleep=time.sleep, do_check=None, next_start=None):
    """Re-check every `step` seconds while a game starts soon. Returns (number of checks, new picks)."""
    do_check = do_check or check
    next_start = next_start or upcoming_start
    t0, n, new = clock(), 0, []
    start = next_start(clock())
    while start is not None and start - clock() <= SOON_SEC and clock() + step - t0 <= limit:
        sleep(step)
        got, _, _, start = do_check()
        n += 1
        new += got
        print_new(got)
    return n, new


def upcoming_start(now):
    """Next game start known from the last check (same scratch database)."""
    con = connect(None if os.environ.get("PMC_DB") else LIVE_DB)
    r = con.execute("SELECT MIN(game_start) FROM markets WHERE closed=0 AND game_start>?", (int(now),)).fetchone()[0]
    con.close()
    return r


# ------------------------------------------------------------------ page


def round_pct(v):
    return D.fmt_pct(v, 0) if round(v * 100) else "0%"


def results_table(ps, tz):
    rows = "".join(
        f"<tr><td>{datetime.fromtimestamp(p['game_start'], tz):%b %-d}</td><td>{D.LEAGUE_ICON.get(p['league'], '')} "
        f"{D.esc(p['label'])} <span class='muted'>· {D.esc(p['game'])}</span></td><td>{p['agree']}–{p['oppose']}</td>"
        f"<td>{p['entry_price'] * 100:.0f}¢</td><td>{D.chip(p)}</td></tr>" for p in ps)
    return ("<table><tr><th>Day</th><th>Bet</th><th>Votes</th><th>Price</th><th>Result</th></tr>" + rows + "</table>")


def type_section(mt, x, picks, board, now, tz):
    """One bet type, complete on its own: record, today's picks, close games, results."""
    K, M = x["key"][6], x["key"][7]
    mine = sorted((p for p in picks if p["track"] == x["id"]), key=lambda p: p["game_start"])
    live = [p for p in mine if p["price_source"] != REPLAY_SRC]
    replayed = [p for p in mine if p["price_source"] == REPLAY_SRC and p["status"] == "settled"]
    done = [p for p in live if p["status"] == "settled"]
    pnl = sum(p["pnl"] for p in done)
    today = datetime.fromtimestamp(now, tz).date()
    todays = [p for p in live if datetime.fromtimestamp(p["game_start"], tz).date() == today]
    A = [f"<section id='{mt}'><h2><span class='tag t-{mt}'>{D.TYPE_NAME[mt]}</span></h2><div class='tiles'>",
         D.tile("Record", D.record_of(done), "wins – losses"),
         D.tile("Paper profit", D.fmt_money(pnl) if done else "$0", "$100 per pick",
                "pos" if pnl > 0 else "neg" if pnl < 0 else ""),
         D.tile("Return", D.fmt_pct(pnl / (len(done) * C.STAKE)) if done else "—", "profit ÷ money bet"),
         D.tile("Proof", f"{len(done)}/{D.PROOF_PICKS}", "picks needed to judge it"), "</div>"]
    if todays:
        A.append("<div class='cards' style='margin-top:12px'>" + "".join(
            D.pick_card(p, tz, {mt: x["key"][3]}, moved_tail="The pick still stands: picks lock when they fire.")
            for p in todays) + "</div>")
    else:
        A.append("<div class='empty' style='margin-top:12px'><b>No pick yet today</b></div>")
    taken = {p["event_id"] for p in live if p["status"] in ("open", "settled")}
    close = sorted(((leading(e), e) for e in board if e["event"] not in taken and e["start"] > now),
                   key=lambda r: (r[0][2] > M, -r[0][1], r[0][2]))
    close = [r for r in close if r[0][1] >= 2][:4]
    if close:
        A.append(f"<p class='muted'>Closest games (needs {K} on one side, at most {M} against)</p><div class='hot'>")
        for (s, on, vs), e in close:
            blocked = f" <span class='warn'>· blocked ({vs} against)</span>" if vs > M else ""
            A.append(f"<div class='hot-row'><span>{D.LEAGUE_ICON.get(e['league'], '')} "
                     f"{datetime.fromtimestamp(e['start'], tz):%-I:%M %p}</span><span>{D.esc(e['game'])} "
                     f"<span class='muted'>· {on} on {D.esc(e['labels'][s])}, {vs} against</span>{blocked}</span>"
                     f"<span class='pips'>{D.pips(min(on, K), K)} {on}/{K}</span></div>")
        A.append("</div>")
    if len(done) >= 2:
        cum, pts = 0.0, [(0, 0.0)]
        for j, p in enumerate(done, 1):
            cum += p["pnl"]
            pts.append((j, cum))
        A.append(line_chart([(D.TYPE_NAME[mt], "var(--s1)", pts)], "pick #", "profit ($)", lambda v: f"{v:.0f}",
                            lambda v: f"${v:,.0f}", height=200))
    if done:
        A.append(results_table(done[::-1][:20], tz))
    if replayed:
        A.append(f"<details><summary>Replayed past days, not in the record: {D.record_of(replayed)}, "
                 f"{D.fmt_money(sum(p['pnl'] for p in replayed))}</summary>{results_table(replayed[::-1][:30], tz)}"
                 f"</details>")
    e = x.get("expect")
    if e:
        A.append(f"<p class='muted'>Past-year test: {e['picks']} picks, {D.fmt_pct(e['roi'])} return, likely range "
                 f"{round_pct(e['ci'][0])} to {round_pct(e['ci'][1])}. Not proof: many rules were tried.</p>")
    return "".join(A) + "</section>"


def build_page(con, now, boards=None, stale=None):
    tz = ZoneInfo(C.TRACK_TZ)
    T.ensure_picks_table(con)
    picks = [dict(zip(D.PICK_FIELDS, r)) for r in con.execute(f"SELECT {', '.join(D.PICK_FIELDS)} FROM paper_picks")]
    A = [f"""<header><div><h1>🎯 Sharps</h1>
<div class='muted'>{datetime.fromtimestamp(now, tz):%A, %B %-d} · paper money only, no real bets</div>
<div class='muted'>Updated {datetime.fromtimestamp(now, tz):%-I:%M %p} ET (<span class='ago' data-t='{now}'></span>)
<button class='refresh' onclick='location.reload()'>↻ Refresh</button></div></div></header>"""]
    if stale:
        A.append(f"<div class='banner'>The list of sharps is from {month_label(stale)} and needs its monthly "
                 f"refresh.</div>")
    rs = rules()
    for mt in D.TYPE_ORDER:
        A.append(type_section(mt, rs[mt], picks, (boards or {}).get(mt, []), now, tz))
    A.append("<section class='rules'><h2>The rule</h2><ul>"
             "<li><b>Sharps</b> are bettors who regularly buy at a better price than the final price before the game. "
             "Each bet type has its own list of 200, built only from past games.</li>"
             "<li>A pick needs <b>7+</b> sharps on one side and <b>at most 1</b> on the other, each with at least half "
             "their usual bet. It is taken 15+ minutes later at the price you could buy at then.</li>"
             "<li>NBA, college hoops, NFL and college football games starting today. One pick per game per bet type.</li>"
             "<li>Game winners, spreads and over/unders are tracked separately. Their results are never added "
             "together.</li></ul><p class='muted'>Paper tracking only: nothing is ever bet for real. Times are "
             "Eastern.</p></section>")
    page = (D.PAGE.replace("<title>My Rule picks</title>", "<title>Sharps picks</title>")
            .replace("many top Polymarket bettors agree", "7 of 200 Polymarket sharps agree")
            .replace("{body}", "\n".join(A)))
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / PAGE_OUT
    out.write_text(page)
    return out


# ------------------------------------------------------------------ replay


def replay_time(fire_t, delay_min, start, tz):
    """First hourly run (:10, 6 AM-11 PM Eastern, on the game's own day) after the rule's wait."""
    first = datetime.fromtimestamp(start, tz).replace(hour=FIRST_HOUR, minute=10, second=0, microsecond=0)
    return D.next_run(max(fire_t + delay_min * 60, int(first.timestamp())) - 1, tz, FIRST_HOUR)


def cmd_replay(a):
    """Past Eastern dates, priced at the last trade at the hourly check. Uses the list of that month."""
    tz, now = ZoneInfo(C.TRACK_TZ), int(time.time())
    snap, _ = T.load_snapshot(now)
    pc = connect(":memory:")
    T.load_picks(pc, PICKS)
    for date in a.dates:
        con = connect(a.db or str(C.DATA_DIR / "sharps_replay.sqlite"))
        d0 = int(datetime.fromisoformat(date).replace(tzinfo=tz).timestamp())
        d1 = min(d0 + 86400, now)
        markets = pull_day(con, d0, d1)
        ok = {r[0] for r in con.execute(f"""SELECT condition_id FROM markets WHERE league IN
            ({','.join('?' * len(C.LEAGUES))})""", list(C.LEAGUES))}
        for mt, x in rules().items():
            games = {}
            for cid, m in markets:
                if m == mt and cid in ok:
                    e = T.evaluate(con, cid, x["key"], d1, snap, mt, pool_key=x["id"])
                    if e and e["fire"]:
                        games.setdefault(e["event"], []).append(e)
            for event, cands in games.items():
                if pc.execute("SELECT 1 FROM paper_picks WHERE track=? AND event_id=? AND status IN "
                              "('open','settled')", (x["id"], event)).fetchone():
                    continue
                for e in sorted(cands, key=lambda e: e["fire"][0]):
                    side, t = e["fire"][1], replay_time(e["fire"][0], x["key"][8], e["start"], tz)
                    price = last_price(con, e["cid"], side, t) if t < e["start"] else None
                    pay = con.execute("SELECT payout0, payout1 FROM markets WHERE condition_id=?",
                                      (e["cid"],)).fetchone()[side]
                    if price is None or pay is None:
                        continue
                    rec = T.pick_record(e, t, price, REPLAY_SRC, "settled", None)
                    rec.update(track=x["id"], why="replay", payout=pay, settled_at=now,
                               pnl=bet_pnl(price, pay, rec["fee_rate"], C.STAKE))
                    pc.execute(f"INSERT OR IGNORE INTO paper_picks ({','.join(rec)}) VALUES "
                               f"({','.join('?' * len(rec))})", list(rec.values()))
                    print(f"  {date} {D.TYPE_NAME[mt]:11} {rec['label']} ({rec['game']}) @ {price:.2f} "
                          f"-> {rec['pnl']:+.0f}")
                    break
        con.close()
    pc.commit()
    T.save_picks(pc, PICKS)
    print("page:", build_page(pc, now))


# ------------------------------------------------------------------ commands


def print_new(new):
    for r in new:
        tag = "*** NEW PICK" if r["status"] == "open" else "signal, skipped"
        print(f"{tag}: {D.TYPE_NAME[r['mtype']]} {r['label']} ({r['game']}) @ {r['entry_price']} "
              f"[{r['agree']} agree, {r['oppose']} oppose] {r['status']}", flush=True)


def cmd_run(a, log_picks=True):
    new, page, boards, start = check(log_picks)
    print_new(new)
    for mt, b in boards.items():
        top = max((leading(e)[1] for e in b), default=0)
        print(f"{D.TYPE_NAME[mt]}: {len(b)} games checked, most agreeing {top}")
    soon = start is not None and start - time.time() <= SOON_SEC
    print(f"run done {iso(int(time.time()))}: {len(new)} new; page {page}; extra checks needed: {'yes' if soon else 'no'}")


def cmd_watch(a):
    n, new = watch()
    print(f"watch done {iso(int(time.time()))}: {n} extra checks, {len(new)} new")


def cmd_dashboard(a):
    con = connect(":memory:")
    T.load_picks(con, PICKS)
    now = int(time.time())
    print(build_page(con, now, stale=T.load_snapshot(now)[1]))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "watch", "today", "dashboard", "replay"])
    ap.add_argument("dates", nargs="*", help="replay: Eastern dates YYYY-MM-DD")
    ap.add_argument("--db", default=None, help="replay: scratch database")
    a = ap.parse_args(argv)
    {"run": cmd_run, "watch": cmd_watch, "today": lambda a: cmd_run(a, False), "dashboard": cmd_dashboard,
     "replay": cmd_replay}[a.cmd](a)


if __name__ == "__main__":
    main()
