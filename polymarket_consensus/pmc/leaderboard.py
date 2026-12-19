"""Leaderboard tracker: follow Polymarket's own top-50 Sports leaderboard (read-only; never places orders).

  python -m pmc.leaderboard run       # hourly: read the leaderboard, flag picks, settle, rebuild the page
  python -m pmc.leaderboard today     # same view, printed, nothing logged
  python -m pmc.leaderboard dashboard # rebuild the page from saved picks (no API calls)
  python -m pmc.leaderboard backfill 2026-12-17 [more dates]   # replay past days (marked, not in the record)

The rule: a pick when 7+ of the top 50 are on one side of a game and at most 2 are on the other.
A bettor counts only with a position of at least half their usual bet (median USD bought per market in their
last 1,000 fills) and at least $100, so small hedges and leftovers aren't votes. Game winner, spread and over/under; NBA, college
basketball, NFL, college football plus the major leagues in C.EXTRA_LEAGUES (NHL, MLB, WNBA, MLS, top soccer, tennis, UFC);
games starting today (Eastern). One pick per game per bet type; a pick locks
when it fires. $100 paper bet at the live best ask.

Kept apart from the main tracker: its own picks file (tracker_state/leaderboard_picks.csv), its own scratch
database and its own page (reports/leaderboard.html). It reuses the main tracker's game download, signal
counting, pick logging and settlement, so both trackers count positions the same way.
"""
import argparse
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from . import api
from . import config as C
from . import dashboard as D
from . import tracker as T
from .backfill import last_price, pull_day
from .core import bet_pnl
from .db import connect
from .report import line_chart
from .timeutil import add_months, iso, month_start

N, K, M = 50, 7, 2              # top 50; 7+ agree; at most 2 against
PERIOD = "month"                # leaderboard window: day | week | month | all
Y = 0.5                         # a position counts at >= 0.5x the bettor's usual bet (same as the other tracks)
MIN_POSITION = 100.0            # ... and at least $100: some top-50 wallets are high-frequency bots with $10-$50
                                # "usual bets", whose leftover inventory would otherwise count as votes
DELAY_MIN = 1                   # take it on the first check after it fires
TRACKS = {mt: f"lb{N}_{mt}" for mt in C.MARKET_TYPES}
KEY = [None, "leaderboard", "all", N, Y, None, K, M, DELAY_MIN, None]   # same layout as the tracker's rule keys
PICKS = T.STATE / "leaderboard_picks.csv"
LIVE_DB = C.DATA_DIR / "lb_live.sqlite"
PAGE_OUT = "leaderboard.html"
LEAGUES = C.ALL_LEAGUES          # the main tracker keeps C.LEAGUES
FIRST_HOUR = 6                  # hourly job runs 6 AM-11 PM Eastern (10 AM until 2026-12-19), for early soccer
FIRST_HOUR_SINCE = datetime(2026, 12, 20, tzinfo=ZoneInfo(C.TRACK_TZ)).timestamp()
REPLAY_SRC = "replay_last_trade"  # picks added by `backfill`: shown apart, never counted in the record


# ------------------------------------------------------------------ the list


def fetch_leaderboard(n=N, period=PERIOD):
    """Polymarket's Sports leaderboard by profit (Data API v2, public GET)."""
    j = api.get(f"{C.DATA_API}/v2/leaderboard", {"time_period": period, "category": "sports", "limit": n})
    return [dict(rank=int(r["rank"]), wallet=r["user_id"].lower(), name=(r.get("user_name") or "").strip(),
                 pnl=float(r.get("pnl") or 0)) for r in (j.get("data") or [])[:n]]


def short_name(name, wallet):
    """Leaderboard names without a username are '0xADDRESS-timestamp': shorten those."""
    if not name or name.lower().startswith("0x"):
        return wallet[:6] + "…" + wallet[-4:]
    return name


def usual_bet(wallet):
    """Median USD bought per market over the wallet's last 1,000 fills (maker and taker). 0 if none."""
    try:
        j = api.get(f"{C.DATA_API}/v2/trades", {"user": wallet, "limit": 1000, "taker_only": "false"})
    except Exception:
        return 0.0
    buys = {}
    for r in j.get("data") or []:
        if r.get("side") == "BUY":
            buys[r["condition_id"]] = buys.get(r["condition_id"], 0.0) + float(r["price"]) * float(r["size"])
    return float(statistics.median(buys.values())) if buys else 0.0


def build_list():
    """[{rank, wallet, name, pnl, med}] for the current top N."""
    board = fetch_leaderboard()
    if not board:
        raise SystemExit("The leaderboard came back empty; not logging anything.")
    with ThreadPoolExecutor(8) as ex:
        for b, med in zip(board, ex.map(usual_bet, [b["wallet"] for b in board])):
            b["med"] = med
    return board


def snapshot_for(board, now):
    """The tracker's expert-list format, same list in this and last month (the signal counter looks up the month
    of every trade, and today's trades can start in last month around midnight on the 1st)."""
    wallets = [b["wallet"] for b in board]
    med = {b["wallet"]: max(b["med"], MIN_POSITION / Y) for b in board if b["med"] > 0}
    m = month_start(now)
    return {mo: {TRACKS[mt]: dict(pool={"all": wallets}, med=med) for mt in C.MARKET_TYPES}
            for mo in (add_months(m, -1), m)}


# ------------------------------------------------------------------ run


def run(log_picks=True, day_end=None):
    con = connect(None if os.environ.get("PMC_DB") else LIVE_DB)
    T.load_picks(con, PICKS)
    now = int(time.time())
    board = build_list()
    snap = snapshot_for(board, now)
    games = T.refresh(con, now, list(C.MARKET_TYPES), day_end, leagues=LEAGUES)
    tok = {cid: (t0, t1) for cid, t0, t1, _ in games}
    con.execute("DROP TABLE IF EXISTS board_x")
    con.execute(D.XBOARD_SQL)
    new, boards = [], {}
    for mt, track in TRACKS.items():
        ev = [e for e in (T.evaluate(con, cid, KEY, now, snap, mt, pool_key=track)
                          for cid, _, _, t in games if t == mt) if e]
        boards[track] = T.per_game(ev)
        T.write_board(con, boards[track], now, "board_x", track)
        new += T.log_rule_picks(con, track, {mt: KEY}, ev, tok, now, None, log_picks)
    T.settle(con, now)
    if log_picks:
        T.save_picks(con, PICKS)
    return new, build_page(con, now, board), boards


# ------------------------------------------------------------------ page


def load_page_data(con, now):
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='paper_picks'").fetchone()
    picks = [dict(zip(D.PICK_FIELDS, r)) for r in con.execute(
        f"SELECT {', '.join(D.PICK_FIELDS)} FROM paper_picks ORDER BY game_start")] if has else []
    picks = [p for p in picks if p["track"] in TRACKS.values()]
    xb = []
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='board_x'").fetchone():
        xb = [dict(zip(["track", "mt", "event", "league", "game", "l0", "l1", "start", "a0", "a1", "n0", "n1",
                        "fired"], r)) for r in con.execute(
            """SELECT track, mtype, event_id, league, game, label0, label1, game_start, a0, a1, n0, n1, fired_side
               FROM board_x WHERE game_start > ? ORDER BY game_start""", (now,))]
    return picks, xb


def watch_rows(xb, picked):
    """Games with 2+ of the top 50 on one side that haven't produced a pick yet, closest first."""
    rows = []
    for b in xb:
        if (b["event"], b["mt"]) in picked:
            continue
        s = 0 if b["a0"] >= b["a1"] else 1
        on, vs = (b["a1"], b["n0"]) if s else (b["a0"], b["n1"])
        if on >= 2:
            rows.append((on, vs, s, b))
    rows.sort(key=lambda r: (-(r[1] <= M), -r[0], r[1], r[3]["start"]))
    return rows


def build_page(con, now, board=None):
    tz = ZoneInfo(C.TRACK_TZ)
    picks, xb = load_page_data(con, now)
    replayed = [p for p in picks if p["price_source"] == REPLAY_SRC]
    picks = [p for p in picks if p["price_source"] != REPLAY_SRC]
    settled = [p for p in picks if p["status"] == "settled"]
    logged = [p for p in picks if p["status"] in ("open", "settled")]
    today = datetime.fromtimestamp(now, tz).date()
    todays = [p for p in picks if datetime.fromtimestamp(p["game_start"], tz).date() == today]
    todays.sort(key=lambda p: (p["game_start"], D.TYPE_ORDER.index(p["mtype"])))
    res = [D.result_of(p) for p in settled]
    pnl = sum(p["pnl"] for p in settled)
    roi = pnl / (len(settled) * C.STAKE) if settled else None
    cur, best = D.streaks(res)
    lv, _ = D.level_for(len(settled))
    nxt = D.next_run(now, tz, FIRST_HOUR)
    A = [f"""<header><div><h1>🏆 Top {N} Leaderboard</h1>
<div class='muted'>{today:%A, %B %-d} · paper money only, no real bets</div>
<div class='muted'>Updated {datetime.fromtimestamp(now, tz):%-I:%M %p} ET (<span class='ago' data-t='{now}'></span>) ·
next update ~{datetime.fromtimestamp(nxt, tz):%-I:%M %p}
<button class='refresh' onclick='location.reload()'>↻ Refresh</button></div></div>
<div class='level'><span class='lv-ico'>{lv[2]}</span><div><div class='muted'>Level</div><b>{lv[1]}</b></div></div></header>"""]
    A.append("<section class='tiles'>"
             + D.tile("Record", D.record_of(settled), "wins – losses, all bet types")
             + D.tile("Paper profit", D.fmt_money(pnl) if settled else "$0", f"$100 per pick · {len(settled)} settled",
                      "pos" if pnl > 0 else "neg" if pnl < 0 else "")
             + D.tile("Return", D.fmt_pct(roi) if roi is not None else "—", "profit ÷ money bet")
             + D.tile("Streak", f"🔥 {cur} W" if cur > 0 else f"🧊 {-cur} L" if cur < 0 else "—", f"best win run: {best}")
             + "</section>")
    A.append("<section><h2>Today's picks</h2>")
    if todays:
        Nmap = {mt: N for mt in C.MARKET_TYPES}
        A.append("<div class='cards'>" + "".join(
            D.pick_card(p, tz, Nmap, moved_tail="The pick still stands: picks lock when they fire.")
            for p in todays) + "</div>")
    else:
        A.append(f"<div class='empty'><div class='big'>No picks yet today</div><div class='muted'>A pick appears when "
                 f"{K}+ of the top {N} sports bettors are on the same side and no more than {M} are on the other. Most "
                 f"show up in the hours before tip-off.</div></div>")
    A.append("</section>")
    picked = {(p["event_id"], p["mtype"]) for p in picks + replayed if p["status"] in ("open", "settled")}
    watch = watch_rows(xb, picked)
    A.append(f"<section><h2>👀 Watching <span class='muted'>(not picks yet: needs {K} on one side, at most {M} "
             f"against)</span></h2>")
    if watch:
        A.append("<div class='hot'>")
        for on, vs, s, b in watch[:12]:
            lab, opp = (b["l1"], b["l0"]) if s else (b["l0"], b["l1"])
            blocked = vs > M
            A.append(f"<div class='hot-row'><span>{D.LEAGUE_ICON.get(b['league'], '')} "
                     f"{datetime.fromtimestamp(b['start'], tz):%-I:%M %p}</span>"
                     f"<span><span class='tag t-{b['mt']}'>{D.TYPE_NAME[b['mt']]}</span> {D.esc(b['game'])}"
                     f" <span class='muted'>· {on} on {D.esc(lab)}, {vs} on {D.esc(opp)}</span>"
                     + (f" <span class='warn'>· blocked ({vs} against)</span>" if blocked else "") + "</span>"
                     f"<span class='pips' title='{on} of {K}'>{D.pips(min(on, K), K)} {on}/{K}</span></div>")
        A.append("</div>")
    else:
        A.append("<p class='muted'>No game is close yet.</p>")
    A.append("</section>")
    A.append("<section><h2>Scorecard by bet type</h2><div class='types'>")
    for t in D.TYPE_ORDER:
        st = [p for p in settled if p["mtype"] == t]
        tp = sum(p["pnl"] for p in st)
        A.append(f"<div class='tcard'><div class='card-top'><span class='tag t-{t}'>{D.TYPE_NAME[t]}</span>"
                 f"<span class='muted'>{len(st)} settled</span></div><div class='trow'>"
                 f"<span class='val sm'>{D.record_of(st)}</span>"
                 f"<span class='val sm {'pos' if tp > 0 else 'neg' if tp < 0 else ''}'>"
                 f"{D.fmt_money(tp) if st else '$0'}</span>"
                 f"<span class='val sm'>{D.fmt_pct(tp / (len(st) * C.STAKE)) if st else '—'}</span></div></div>")
    A.append("</div></section>")
    A.append("<section><h2>Badges</h2><div class='badges'>")
    for ico, name, desc, got in D.badges(settled, logged, tz):
        A.append(f"<div class='badge {'got' if got else 'locked'}'><div class='b-ico'>{ico if got else '🔒'}</div>"
                 f"<div><b>{name}</b><div class='muted'>{desc}</div></div></div>")
    A.append("</div></section>")
    if len(settled) >= 2:
        cum, pts = 0.0, [(0, 0.0)]
        for j, p in enumerate(settled, 1):
            cum += p["pnl"]
            pts.append((j, cum))
        A.append("<section><h2>Paper profit over time</h2>"
                 + line_chart([(f"Top {N}", "var(--s1)", pts)], "pick #", "profit ($)", lambda v: f"{v:.0f}",
                              lambda v: f"${v:,.0f}", height=240) + "</section>")
    recent = [p for p in reversed(picks) if p["status"] == "settled"][:20]
    if recent:
        A.append("<section><h2>Results</h2><table><tr><th>Day</th><th>Bet</th><th>Votes</th><th>Price</th>"
                 "<th>Result</th></tr>")
        for p in recent:
            A.append(f"<tr><td>{datetime.fromtimestamp(p['game_start'], tz):%b %-d}</td>"
                     f"<td><span class='tag t-{p['mtype']}'>{D.TYPE_NAME[p['mtype']]}</span> "
                     f"{D.LEAGUE_ICON.get(p['league'], '')} {D.esc(p['label'])} <span class='muted'>· "
                     f"{D.esc(p['game'])}</span></td><td>{p['agree']}–{p['oppose']}</td>"
                     f"<td>{p['entry_price'] * 100:.0f}¢</td><td>{D.chip(p)}</td></tr>")
        A.append("</table></section>")
    if replayed:
        rp = sum(p["pnl"] or 0 for p in replayed)
        A.append(f"<section><h2>Replayed past days <span class='muted'>(not in the record above)</span></h2>"
                 f"<p class='muted'>Picks the hourly check didn't log, found afterwards from trade history using "
                 f"<b>today's</b> top {N}. Today's list already favors people who won those games, so these look "
                 f"better than live picks would have. Price = last trade at the hourly check after the signal. "
                 f"{D.record_of(replayed)} · {D.fmt_money(rp)}</p><table><tr><th>Day</th><th>Bet</th><th>Votes</th>"
                 f"<th>Price</th><th>Result</th></tr>")
        for p in sorted(replayed, key=lambda p: p["game_start"], reverse=True)[:30]:
            A.append(f"<tr><td>{datetime.fromtimestamp(p['game_start'], tz):%b %-d}</td>"
                     f"<td><span class='tag t-{p['mtype']}'>{D.TYPE_NAME[p['mtype']]}</span> "
                     f"{D.LEAGUE_ICON.get(p['league'], '')} {D.esc(p['label'])} <span class='muted'>· "
                     f"{D.esc(p['game'])}</span></td><td>{p['agree']}–{p['oppose']}</td>"
                     f"<td>{p['entry_price'] * 100:.0f}¢</td><td>{D.chip(p)}</td></tr>")
        A.append("</table></section>")
    if board:
        A.append(f"<section><details><summary>The top {N} right now (Sports leaderboard, last 30 days, by profit)"
                 f"</summary><table><tr><th>#</th><th>Bettor</th><th>30-day profit</th><th>Usual bet</th></tr>")
        for b in board:
            A.append(f"<tr><td>{b['rank']}</td><td>{D.esc(short_name(b['name'], b['wallet']))}</td>"
                     f"<td>{D.fmt_money(b['pnl'])}</td><td>{'$' + format(round(b['med']), ',') if b['med'] else '—'}"
                     f"</td></tr>")
        A.append("</table></details></section>")
    A.append(f"<section class='rules'><h2>The rule</h2><ul>"
             f"<li>The <b>top {N}</b> on Polymarket's <b>Sports leaderboard</b> (most profit in the last 30 days), "
             f"re-read every hour.</li>"
             f"<li>Pick a side when <b>{K}+</b> of them are on it and <b>no more than {M}</b> are on the other side. "
             f"A bettor counts only with at least half their usual bet (and at least $100) on the game, so small hedges "
             f"don't count.</li>"
             f"<li>Game winners, spreads and over/unders for the NBA, college hoops, the NFL, college football, the NHL, "
             f"MLB, WNBA, MLS, top European soccer (Premier League, La Liga, Bundesliga, Serie A, Ligue 1, Champions "
             f"League), ATP/WTA tennis and UFC; "
             f"games starting today only. One pick per game per bet type; it locks when it fires. $100 paper bet at "
             f"the price you could buy at that moment.</li>"
             f"<li>No backtest: an old game can't be tested against today's leaderboard, because the list already "
             f"includes people who won those games. Live paper picks are the test.</li></ul>"
             f"<p class='muted'>Paper tracking only: nothing is ever bet for real. Times are Eastern.</p></section>")
    page = (D.PAGE.replace("<title>My Rule picks</title>", f"<title>Top {N} Leaderboard picks</title>")
            .replace("A daily sports picks board that flags a bet when many top Polymarket bettors agree",
                     f"A daily sports picks board that flags a bet when {K} of the top {N} bettors on Polymarket's "
                     f"Sports leaderboard agree")
            .replace("{body}", "\n".join(A)))
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / PAGE_OUT
    out.write_text(page)
    return out


# ------------------------------------------------------------------ commands


def cmd_run(a):
    new, page, _ = run(log_picks=True)
    for r in new:
        tag = "*** NEW PICK" if r["status"] == "open" else "signal, skipped"
        print(f"{tag}: {T.TYPE_NAME[r['mtype']]} {r['label']} ({r['game']}) @ {r['entry_price']} "
              f"[{r['agree']} agree, {r['oppose']} oppose] {r['status']}")
    print(f"run done {iso(int(time.time()))}: {len(new)} new picks; page {page}")


def cmd_today(a):
    _, page, boards = run(log_picks=False, day_end=T.day_end_for(a.date))
    tz = ZoneInfo(C.TRACK_TZ)
    rows = watch_rows([dict(track=t, mt=e["mt"], event=e["event"], league=e["league"], game=e["game"],
                            l0=e["labels"][0], l1=e["labels"][1], start=e["start"], a0=e["counts"][0],
                            a1=e["counts"][1], n0=e["counts"][2], n1=e["counts"][3],
                            fired=e["fire"][1] if e["fire"] else None)
                       for t, evs in boards.items() for e in evs], set())
    print(f"Top {N} sports leaderboard: needs {K}+ agreeing, at most {M} against. Closest games:")
    for on, vs, s, b in rows[:15]:
        lab = b["l1"] if s else b["l0"]
        tag = "PICK" if b["fired"] is not None else ("blocked" if vs > M else f"{K - on} more needed" if on < K else "")
        print(f"  {datetime.fromtimestamp(b['start'], tz):%a %-I:%M %p} {b['league'].upper():4} "
              f"{T.TYPE_NAME[b['mt']]:11} {lab[:26]:26} {on:>2} on it, {vs} against  ({b['game'][:40]})  {tag}")
    if not rows:
        print("  (no games with 2+ of them on one side yet)")
    print("page:", page)


def cmd_dashboard(a):
    con = connect(":memory:")
    T.load_picks(con, PICKS)
    print(build_page(con, int(time.time())))


def check_time(fire_t, start, tz):
    """When the hourly run would have taken a signal: the first run (D.next_run: ~:10, FIRST_HOUR-11 PM Eastern; 10 AM
    before FIRST_HOUR_SINCE) after the 1-minute wait, and not before the game's own day (the run only looks at games
    starting today)."""
    h = FIRST_HOUR if start >= FIRST_HOUR_SINCE else 10
    first = int(datetime.fromtimestamp(start, tz).replace(hour=h, minute=10, second=0, microsecond=0).timestamp())
    return D.next_run(max(fire_t + DELAY_MIN * 60, first) - 1, tz, h)


def replay_day(con, markets, snap, day1, tz):
    """Yield (ev, t_entry, price) for the first buyable line per (game, bet type) that fired before tip-off."""
    for mt, track in TRACKS.items():
        evs = [e for e in (T.evaluate(con, c, KEY, day1, snap, mt, pool_key=track) for c, m in markets if m == mt)
               if e and e["fire"]]
        games = {}
        for e in evs:
            games.setdefault(e["event"], []).append(e)
        for cands in games.values():
            for e in sorted(cands, key=lambda e: e["fire"][0]):
                tau = check_time(e["fire"][0], e["start"], tz)
                if tau >= e["start"]:
                    break                     # the hourly run would have seen it only after tip-off
                p = last_price(con, e["cid"], e["fire"][1], tau)
                if p is not None:
                    yield track, e, tau, p
                    break


def cmd_backfill(a):
    """Replay past Eastern dates with today's top N; add settled picks the live run didn't log (marked REPLAY_SRC)."""
    tz = ZoneInfo(C.TRACK_TZ)
    now = int(time.time())
    con = connect(a.db or str(C.DATA_DIR / "lb_backfill.sqlite"))
    board = build_list()
    snap = snapshot_for(board, now)
    pc = connect(":memory:")
    T.load_picks(pc, PICKS)
    have = {(r[0], r[1]) for r in pc.execute("SELECT track, condition_id FROM paper_picks")}
    locked = {(r[0], r[1], r[2]) for r in pc.execute(
        "SELECT track, event_id, mtype FROM paper_picks WHERE status IN ('open', 'settled')")}
    added = []
    for date in a.dates:
        day0 = int(datetime.fromisoformat(date).replace(tzinfo=tz).timestamp())
        day1 = min(day0 + 86400, now)
        markets = pull_day(con, day0, day1, LEAGUES)
        print(f"{date}: {len(markets)} markets")
        for track, ev, t, price in replay_day(con, markets, snap, day1, tz):
            if (track, ev["cid"]) in have or (track, ev["event"], ev["mt"]) in locked:
                continue
            pay = con.execute("SELECT payout0, payout1 FROM markets WHERE condition_id=?", (ev["cid"],)).fetchone()
            pay = pay[ev["fire"][1]] if pay else None
            if pay is None:
                print(f"  not settled yet, skipped: {ev['labels'][ev['fire'][1]]} ({ev['game']})")
                continue
            rec = T.pick_record(ev, t, price, REPLAY_SRC, "settled", None)
            rec.update(track=track, why="replay", payout=pay, pnl=bet_pnl(price, pay, rec["fee_rate"], C.STAKE),
                       settled_at=now)
            pc.execute(f"INSERT INTO paper_picks ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})",
                       list(rec.values()))
            locked.add((track, ev["event"], ev["mt"]))
            added.append(rec)
            res = "WON" if pay >= 0.99 else "LOST" if pay <= 0.01 else "PUSH"
            print(f"  {datetime.fromtimestamp(ev['start'], tz):%a %-I:%M %p} {ev['league'].upper():4} "
                  f"{T.TYPE_NAME[ev['mt']]:11} {rec['label'][:30]:30} ({ev['game'][:36]}) "
                  f"{rec['agree']}-{rec['oppose']} @ {100 * price:.0f}c -> {res} {rec['pnl']:+.0f}")
    pc.commit()
    T.save_picks(pc, PICKS)
    print(f"{len(added)} replayed picks added to {PICKS}")
    print("page:", build_page(pc, now, board))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "today", "dashboard", "backfill"])
    ap.add_argument("dates", nargs="*", help="backfill: Eastern dates YYYY-MM-DD")
    ap.add_argument("--date", default=None, help="today: preview games up to the end of this Eastern date (YYYY-MM-DD)")
    ap.add_argument("--db", default=None, help="backfill: scratch database (default data/lb_backfill.sqlite)")
    a = ap.parse_args(argv)
    {"run": cmd_run, "today": cmd_today, "dashboard": cmd_dashboard, "backfill": cmd_backfill}[a.cmd](a)


if __name__ == "__main__":
    main()
