"""Picks page: reports/picks.html, rebuilt by every `tracker run` (or `tracker dashboard`).

Today's picks for every approved bet type (game winner, spread, over/under) plus a game-style scoreboard:
record, streaks, levels, badges, and a "proof meter" per bet type. Paper money only. Times in Eastern.
Reads SQLite tables `paper_picks` and `board`; makes no API calls.
"""
import html
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config as C
from .core import bet_pnl
from .report import line_chart

LEVELS = [(0, "Tryouts", "🧢"), (10, "Rookie", "🌱"), (25, "Starter", "🏀"), (50, "All-Star", "⭐"),
          (100, "MVP", "🏆"), (200, "Hall of Fame", "👑")]
PROOF_PICKS = 200        # per bet type: roughly how many picks before a ~+17% edge stands out from luck (≈2 SE)
LEAGUE_ICON = {"nba": "🏀", "cbb": "🏀", "nfl": "🏈", "cfb": "🏈", "nhl": "🏒", "mlb": "⚾", "wnba": "🏀",
               "mls": "⚽", "epl": "⚽", "lal": "⚽", "bun": "⚽", "sea": "⚽", "fl1": "⚽", "ucl": "⚽", "atp": "🎾",
               "wta": "🎾", "ufc": "🥊"}
LEAGUE_NAME = {"nba": "NBA", "cbb": "College hoops", "nfl": "NFL", "cfb": "College football", "nhl": "NHL",
               "mlb": "MLB", "wnba": "WNBA", "mls": "MLS", "epl": "Premier League", "lal": "La Liga",
               "bun": "Bundesliga", "sea": "Serie A", "fl1": "Ligue 1", "ucl": "Champions League", "atp": "ATP",
               "wta": "WTA", "ufc": "UFC"}
TYPE_NAME = {"moneyline": "Game winner", "spreads": "Spread", "totals": "Over/Under"}
TYPE_ORDER = ("moneyline", "spreads", "totals")

BOARD_SQL = """CREATE TABLE IF NOT EXISTS board (
    condition_id TEXT PRIMARY KEY, mtype TEXT, event_id TEXT, league TEXT, game TEXT, label0 TEXT, label1 TEXT,
    game_start INTEGER, a0 INTEGER, a1 INTEGER, n0 INTEGER, n1 INTEGER, fired_side INTEGER, t_fire INTEGER,
    updated_at INTEGER)"""
XBOARD_SQL = (BOARD_SQL.replace("board (\n    condition_id TEXT PRIMARY KEY,", "board_x (\n    track TEXT, condition_id TEXT,")
              .replace("updated_at INTEGER)", "updated_at INTEGER, note TEXT)"))
PICK_FIELDS = ["track", "condition_id", "mtype", "event_id", "league", "game", "label", "other_label", "side", "game_start",
               "entry_price", "fee_rate", "agree", "oppose", "status", "payout", "pnl", "agree_now", "oppose_now",
               "t_detected", "why", "price_source"]


def late(p):
    """Picks added after the game (pmc.backfill) are marked so they can be told apart from live ones."""
    return (" <span class='muted'>(added after the game)</span>"
            if str(p.get("price_source") or "").startswith("backfill") else "")


def esc(s):
    return html.escape(str(s if s is not None else ""))


def result_of(p):
    """'W', 'L' or 'P' (push / 50-50 refund) for a settled pick."""
    if p["payout"] is None:
        return None
    return "W" if p["payout"] >= 0.99 else "L" if p["payout"] <= 0.01 else "P"


def streaks(results):
    """(current streak: +wins / -losses, best win streak). Pushes neither extend nor break a run."""
    best = run = 0
    for r in results:
        if r == "W":
            run += 1
            best = max(best, run)
        elif r == "L":
            run = 0
    last = [r for r in results if r != "P"]
    cur = 0
    if last:
        n = 0
        for r in reversed(last):
            if r != last[-1]:
                break
            n += 1
        cur = n if last[-1] == "W" else -n
    return cur, best


def level_for(n):
    cur = LEVELS[0]
    for lv in LEVELS:
        if n >= lv[0]:
            cur = lv
    return cur, next((lv for lv in LEVELS if lv[0] > n), None)


def badges(settled, logged, tz):
    res = [result_of(p) for p in settled]
    wins = [p for p, r in zip(settled, res) if r == "W"]
    n = len(settled)
    run = best = 0
    for r in res:
        run = run + 1 if r == "W" else 0 if r == "L" else run
        best = max(best, run)
    days = {}
    for p, r in zip(settled, res):
        days.setdefault(datetime.fromtimestamp(p["game_start"], tz).date(), []).append(r)
    pnl = sum(p["pnl"] for p in settled)
    win_rate = len(wins) / n if n else 0
    implied = sum(p["entry_price"] for p in settled) / n if n else 0
    types_won = {p["mtype"] for p in wins}
    return [
        ("🎟️", "First Pick", "The experts agreed for the first time", len(logged) > 0),
        ("✅", "First Win", "A pick cashed", bool(wins)),
        ("🎩", "Hat Trick", "3 wins in a row", best >= 3),
        ("🐶", "Underdog Bite", "Won a pick priced 40¢ or less", any(p["entry_price"] <= 0.40 for p in wins)),
        ("🧹", "Clean Sweep", "2+ picks in one day, all won", any(len(v) >= 2 and all(r == "W" for r in v)
                                                                  for v in days.values())),
        ("🎰", "Triple Threat", "Won a game winner, a spread and an over/under", len(types_won) >= 3),
        ("📈", "Beat the Book", "After 25 picks, won more often than the prices implied", n >= 25 and win_rate > implied),
        ("💰", "In the Green at 50", "50 picks and still in profit", n >= 50 and pnl > 0),
        ("💯", "Century", "100 picks settled", n >= 100),
    ]


def fmt_money(v):
    return ("+" if v > 0 else "−" if v < 0 else "") + f"${abs(v):,.0f}"


def fmt_pct(v, nd=1):
    return f"{v * 100:+.{nd}f}%".replace("-", "−")


def take_text(p):
    lab = esc(p["label"])
    if p["mtype"] == "moneyline":
        return f"TAKE <b>{lab}</b> to win <span class='muted'>vs {esc(p['other_label'])}</span>"
    return f"TAKE <b>{lab}</b> <span class='muted'>· {esc(p['game'])}</span>"


def chip(p):
    st = p["status"]
    if st == "pending":
        return "<span class='chip c-live'>⏳ LOCKING IN</span>"
    if st.startswith("skipped"):
        return "<span class='chip c-dim'>⏭ SKIPPED</span>"
    if st == "open":
        return "<span class='chip c-live'>" + ("🔴 IN PLAY" if p["game_start"] <= time.time() else "🟢 OPEN") + "</span>"
    return {"W": f"<span class='chip c-win'>✅ WON {fmt_money(p['pnl'])}</span>",
            "L": f"<span class='chip c-loss'>❌ LOST {fmt_money(p['pnl'])}</span>",
            "P": f"<span class='chip c-dim'>↔ PUSH {fmt_money(p['pnl'])}</span>"}[result_of(p)]


def moved_note(p, tail="The pick still stands (the backtest kept picks like this)."):
    """Shown when top bettors moved after the pick. Informational: the pick stays (that is how it was backtested)."""
    an, on = p.get("agree_now"), p.get("oppose_now")
    if an is None or on is None or (on <= p["oppose"] and an >= p["agree"]):
        return ""
    return (f"<div class='moved'>⚠ Since the pick: now <b>{an}</b> top bettors on {esc(p['label'])}, "
            f"<b>{on}</b> on {esc(p['other_label'])}. {tail}</div>")


def pick_card(p, tz, N, moved_tail=None):
    lg = p["league"]
    when = datetime.fromtimestamp(p["game_start"], tz).strftime("%-I:%M %p ET")
    head = (f"<div class='card-top'><span><span class='tag t-{p['mtype']}'>{TYPE_NAME[p['mtype']]}</span> "
            f"{LEAGUE_ICON.get(lg, '🎯')} {LEAGUE_NAME.get(lg, lg.upper())} · {when}</span>{chip(p)}</div>")
    pre = "" if p["status"] == "pending" else "When picked: "
    sharps = (f"<div class='sharps'>{pre}<b>{p['agree']}</b> of the top {N.get(p['mtype'], '')} bettors on "
              f"{esc(p['label'])} · <b>{p['oppose']}</b> on {esc(p['other_label'])}</div>")
    if p["status"] == "pending":
        return (f"<div class='card pick'>{head}<div class='take'>{take_text(p)}</div><div class='muted'>The experts just "
                f"agreed. The price gets locked in on the next check.</div>{sharps}</div>")
    if p["status"].startswith("skipped"):
        why = {"skipped_price_band": (f"price was {p['entry_price'] * 100:.0f}¢, outside the range we allow"
                                      if p["entry_price"] is not None else "price outside the range we allow"),
               "skipped_no_price": "no one was selling when we checked",
               "skipped_started": "the game had already started when we checked"}.get(p["status"], p["status"])
        return (f"<div class='card dim'>{head}<div class='take'>Pass: {take_text(p)[5:]}</div><div class='muted'>The "
                f"signal fired, but we skipped it: {esc(why)}. Doesn't count toward the record.</div>{sharps}</div>")
    price = p["entry_price"]
    win_amt = bet_pnl(price, 1.0, p["fee_rate"] or 0.0, C.STAKE)
    body = (f"<div class='take'>{take_text(p)}</div>"
            f"<div class='price'>at <b>{price * 100:.0f}¢</b> <span class='muted'>(the market gives it a {price:.0%} "
            f"chance)</span></div><div class='payout'>Paper bet ${C.STAKE:.0f} → wins <b>{fmt_money(win_amt)}</b> if "
            f"right, loses ${C.STAKE:.0f} if wrong</div>")
    if p["status"] == "open" and p["game_start"] > time.time():
        body += f"<div class='muted'>Starts <span class='cd' data-t='{int(p['game_start'])}'></span></div>"
    cls = {"W": "won", "L": "lost"}.get(result_of(p), "")
    mv = moved_note(p, moved_tail) if moved_tail else moved_note(p)
    return f"<div class='card pick {cls}'>{head}{body}{mv}{sharps}</div>"


def pips(n, k):
    return "".join("<i class='pip on'></i>" if i < n else "<i class='pip'></i>" for i in range(k))


def tile(label, value, sub, cls=""):
    return (f"<div class='tile'><div class='muted'>{label}</div><div class='val {cls}'>{value}</div>"
            f"<div class='muted'>{sub}</div></div>")


def record_of(ps):
    res = [result_of(p) for p in ps]
    W, L, P = res.count("W"), res.count("L"), res.count("P")
    return f"{W}–{L}" + (f"–{P}" if P else "")


def next_run(now, tz, first_hour=10):
    """When the hourly update next publishes: ~:10 past each hour, first_hour (default 10 AM)-11 PM Eastern."""
    d = datetime.fromtimestamp(now, tz)
    for h in range(0, 48):
        t = (d.replace(minute=10, second=0, microsecond=0) + __import__("datetime").timedelta(hours=h))
        if first_hour <= t.hour <= 23 and t.timestamp() > now:
            return int(t.timestamp())
    return now


WHY_TEXT = {"sharps": "Sharps list on it", "return": "Highest-return list on it", "fade": "Fade", "split": "Split"}


def mine_card(p, tz):
    """A pick card for your rule: what each list did and why this side."""
    when = datetime.fromtimestamp(p["game_start"], tz).strftime("%-I:%M %p ET")
    head = (f"<div class='card-top'><span><span class='tag t-{p['mtype']}'>{TYPE_NAME[p['mtype']]}</span> "
            f"{LEAGUE_ICON.get(p['league'], '🎯')} {LEAGUE_NAME.get(p['league'], p['league'].upper())} · {when}</span>"
            f"{chip(p) if p['status'] != 'pending' else ''}</div>")
    if p["status"] == "pending":
        return (f"<div class='card pick'>{head}<div class='take'>⏳ {esc(p['plan'])}</div><div class='muted'>"
                f"{esc(p['note'])}. Locks at the last check before tip-off (~1 h before); can still change until then."
                f"</div></div>")
    if p["status"] == "skipped_split":
        return (f"<div class='card dim'>{head}<div class='take'>🚫 No pick · {esc(p['game'])}</div><div class='muted'>"
                f"The two lists were on opposite sides, so your rule passes.</div></div>")
    if p["status"].startswith("skipped"):
        return (f"<div class='card dim'>{head}<div class='take'>Pass: {take_text(p)[5:]}</div><div class='muted'>"
                f"Skipped ({esc(p['status'][8:].replace('_', ' '))}). Doesn't count.</div></div>")
    why = (f"🔄 <b>Fade:</b> both lists were on {esc(p['other_label'])} ({p['oppose']} top bettors), so we take the other side"
           if p.get("why") == "fade" else
           f"{'🧠 Sharps' if p.get('why') == 'sharps' else '💰 Highest-return'} list: <b>{p['agree']}</b> on it, "
           f"<b>{p['oppose']}</b> against; the other list wasn't at 7:1")
    price = p["entry_price"]
    win_amt = bet_pnl(price, 1.0, p["fee_rate"] or 0.0, C.STAKE)
    body = (f"<div class='take'>{take_text(p)}</div>"
            f"<div class='price'>at <b>{price * 100:.0f}¢</b> <span class='muted'>(the market gives it a {price:.0%} "
            f"chance)</span>{late(p)}</div><div class='payout'>Paper bet ${C.STAKE:.0f} → wins <b>{fmt_money(win_amt)}"
            f"</b> if right, loses ${C.STAKE:.0f} if wrong</div>")
    if p["status"] == "open" and p["game_start"] > time.time():
        body += f"<div class='muted'>Starts <span class='cd' data-t='{int(p['game_start'])}'></span></div>"
    cls = {"W": "won", "L": "lost"}.get(result_of(p), "")
    return f"<div class='card pick {cls}'>{head}{body}<div class='sharps'>{why}</div></div>"


def build_mine(con, now, stale, exps, tz):
    """The page for your rule only (the tracks with list 'combo'). Other tracks keep logging but aren't shown."""
    ids = {x["id"]: x for x in exps if x.get("list") == "combo"}
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='paper_picks'").fetchone()
    have = {r[1] for r in con.execute("PRAGMA table_info(paper_picks)")} if has else set()
    sel = ", ".join(c if c in have else f"NULL AS {c}" for c in PICK_FIELDS)
    picks = [dict(zip(PICK_FIELDS, r)) for r in con.execute(
        f"SELECT {sel} FROM paper_picks ORDER BY game_start")] if has else []
    picks = [p for p in picks if p["track"] in ids]
    settled = [p for p in picks if p["status"] == "settled"]
    logged = [p for p in picks if p["status"] in ("open", "settled")]
    xb = []
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='board_x'").fetchone():
        xb = [dict(zip(["track", "cid", "mt", "event", "league", "game", "l0", "l1", "start", "a0", "a1", "n0", "n1",
                        "fired", "note"], r)) for r in con.execute(
            """SELECT track, condition_id, mtype, event_id, league, game, label0, label1, game_start, a0, a1, n0, n1,
               fired_side, note FROM board_x WHERE game_start > ? ORDER BY game_start""", (now,)) if r[0] in ids]
    today = datetime.fromtimestamp(now, tz).date()
    todays = [p for p in picks if datetime.fromtimestamp(p["game_start"], tz).date() == today
              and p["status"] in ("open", "settled", "skipped_split")]
    done = {(p["event_id"], p["mtype"]) for p in picks if p["status"] in ("open", "settled", "skipped_split")}
    for b in xb:             # fired, not locked yet: shown as "would pick" until the last check before tip-off
        if b["fired"] is not None and (b["event"], b["mt"]) not in done:
            why, txt = (b["note"] or "|").split("|", 1)
            lab, opp = (b["l1"], b["l0"]) if b["fired"] else (b["l0"], b["l1"])
            plan = ("No pick: the lists are on opposite sides" if why == "split" else
                    f"Would FADE → take {lab}" if why == "fade" else f"Would take {lab}")
            todays.append(dict(mtype=b["mt"], league=b["league"], game=b["game"], game_start=b["start"],
                               status="pending", plan=plan, note=txt))
    todays.sort(key=lambda p: (p["game_start"], TYPE_ORDER.index(p["mtype"])))
    res = [result_of(p) for p in settled]
    pnl = sum(p["pnl"] for p in settled)
    roi = pnl / (len(settled) * C.STAKE) if settled else None
    cur, best = streaks(res)
    lv, nxt = level_for(len(settled))
    nxt_run = next_run(now, tz)
    A = [f"""<header><div><h1>🎯 My Rule</h1>
<div class='muted'>{today:%A, %B %-d} · paper money only, no real bets</div>
<div class='muted'>Updated {datetime.fromtimestamp(now, tz):%-I:%M %p} ET (<span class='ago' data-t='{now}'></span>) ·
next update ~{datetime.fromtimestamp(nxt_run, tz):%-I:%M %p}
<button class='refresh' onclick='location.reload()'>↻ Refresh</button></div></div>
<div class='level'><span class='lv-ico'>{lv[2]}</span><div><div class='muted'>Level</div><b>{lv[1]}</b></div></div></header>"""]
    if stale:
        A.append(f"<div class='banner'>⚠ This month's expert lists haven't been rebuilt yet: picks use the "
                 f"{datetime.fromtimestamp(stale, tz):%B} lists.</div>")
    A.append("<section class='tiles'>"
             + tile("Record", record_of(settled), "wins – losses, all bet types")
             + tile("Paper profit", fmt_money(pnl) if settled else "$0", f"$100 per pick · {len(settled)} settled",
                    "pos" if pnl > 0 else "neg" if pnl < 0 else "")
             + tile("Return", fmt_pct(roi) if roi is not None else "—", "profit ÷ money bet")
             + tile("Streak", f"🔥 {cur} W" if cur > 0 else f"🧊 {-cur} L" if cur < 0 else "—", f"best win run: {best}")
             + "</section>")
    A.append("<section><h2>Today's picks</h2>")
    if todays:
        A.append("<div class='cards'>" + "".join(mine_card(p, tz) for p in todays) + "</div>")
    else:
        A.append("<div class='empty'><div class='big'>No picks yet today</div><div class='muted'>A pick appears when "
                 "7+ of the sharps or 7+ of the highest-return bettors agree (at most 1 against). Most show up 1–3 "
                 "hours before the game.</div></div>")
    A.append("</section>")
    watch = []
    for b in xb:
        if b["fired"] is None:
            on = max(b["a0"], b["a1"])
            if on >= 2:
                watch.append((on, b))
    watch.sort(key=lambda w: (-w[0], w[1]["start"]))
    A.append("<section><h2>👀 Watching <span class='muted'>(not picks yet: a list needs 7 on one side)</span></h2>")
    if watch:
        A.append("<div class='hot'>")
        for on, b in watch[:10]:
            txt = (b["note"] or "|").split("|", 1)[1]
            A.append(f"<div class='hot-row'><span>{LEAGUE_ICON.get(b['league'], '')} "
                     f"{datetime.fromtimestamp(b['start'], tz):%-I:%M %p}</span>"
                     f"<span><span class='tag t-{b['mt']}'>{TYPE_NAME[b['mt']]}</span> {esc(b['game'])}"
                     f" <span class='muted'>· {esc(txt)}</span></span>"
                     f"<span class='pips' title='{on} of 7'>{pips(min(on, 7), 7)} {on}/7</span></div>")
        A.append("</div>")
    else:
        A.append("<p class='muted'>No game is close yet.</p>")
    A.append("</section>")
    A.append("<section><h2>Scorecard by bet type</h2><div class='types'>")
    for t in TYPE_ORDER:
        st = [p for p in settled if p["mtype"] == t]
        tp = sum(p["pnl"] for p in st)
        A.append(f"<div class='tcard'><div class='card-top'><span class='tag t-{t}'>{TYPE_NAME[t]}</span>"
                 f"<span class='muted'>{len(st)} settled</span></div><div class='trow'>"
                 f"<span class='val sm'>{record_of(st)}</span>"
                 f"<span class='val sm {'pos' if tp > 0 else 'neg' if tp < 0 else ''}'>{fmt_money(tp) if st else '$0'}</span>"
                 f"<span class='val sm'>{fmt_pct(tp / (len(st) * C.STAKE)) if st else '—'}</span></div></div>")
    A.append("</div>")
    kinds = [(k, [p for p in settled if p.get("why") == k]) for k in ("sharps", "return", "fade")]
    A.append("<p class='muted'>By reason: " + " · ".join(
        f"{WHY_TEXT[k]} {record_of(v)} ({fmt_money(sum(p['pnl'] for p in v)) if v else '$0'})" for k, v in kinds)
        + f" · Splits passed: {sum(p['status'] == 'skipped_split' for p in picks)}</p></section>")
    A.append("<section><h2>Badges</h2><div class='badges'>")
    for ico, name, desc, got in badges(settled, logged, tz):
        A.append(f"<div class='badge {'got' if got else 'locked'}'><div class='b-ico'>{ico if got else '🔒'}</div>"
                 f"<div><b>{name}</b><div class='muted'>{desc}</div></div></div>")
    A.append("</div></section>")
    if len(settled) >= 2:
        cum, pts = 0.0, [(0, 0.0)]
        for j, p in enumerate(settled, 1):
            cum += p["pnl"]
            pts.append((j, cum))
        A.append("<section><h2>Paper profit over time</h2>"
                 + line_chart([("My rule", "var(--s1)", pts)], "pick #", "profit ($)", lambda v: f"{v:.0f}",
                              lambda v: f"${v:,.0f}", height=240) + "</section>")
    recent = [p for p in reversed(picks) if p["status"] == "settled"][:20]
    if recent:
        A.append("<section><h2>Results</h2><table><tr><th>Day</th><th>Bet</th><th>Why</th><th>Price</th><th>Result</th></tr>")
        for p in recent:
            A.append(f"<tr><td>{datetime.fromtimestamp(p['game_start'], tz):%b %-d}</td>"
                     f"<td><span class='tag t-{p['mtype']}'>{TYPE_NAME[p['mtype']]}</span> "
                     f"{LEAGUE_ICON.get(p['league'], '')} {esc(p['label'])} <span class='muted'>· {esc(p['game'])}</span>"
                     f"{late(p)}</td><td>{WHY_TEXT.get(p.get('why'), '')}</td>"
                     f"<td>{p['entry_price'] * 100:.0f}¢</td><td>{chip(p)}</td></tr>")
        A.append("</table></section>")
    A.append("<section class='rules'><h2>The rule</h2><ul>"
             "<li>Two lists of 200 Polymarket bettors, rebuilt monthly from past results only: <b>Sharps</b> (they "
             "consistently get better prices than where the line closes) and <b>Highest return</b> (best return % "
             "over the last 3 months).</li>"
             "<li>A list is <b>on</b> a side when <b>7+</b> of its bettors are on it and <b>at most 1</b> on the other side.</li>"
             "<li>Only one list on → <b>take that side</b>. Both on the same side → <b>fade</b> (take the other side). "
             "Opposite sides → <b>no pick</b>.</li>"
             "<li>Game winners, spreads and over/unders; games starting today only. Decided at the last hourly check "
             "before tip-off. $100 paper bet per pick.</li></ul>"
             "<p class='muted'>Paper tracking only: nothing is ever bet for real. Times are Eastern.</p></section>")
    page = PAGE.replace("{body}", "\n".join(A))
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / "picks.html"
    out.write_text(page)
    return out


def build(con, appr, now=None, stale=None, exps=None):
    now = int(now or time.time())
    tz = ZoneInfo(C.TRACK_TZ)
    if exps and any(x.get("list") == "combo" for x in exps):
        return build_mine(con, now, stale, exps, tz)
    types = [t for t in TYPE_ORDER if t in appr]
    keys = {t: appr[t]["key"] for t in types}
    N = {t: keys[t][3] for t in types}
    con.execute(BOARD_SQL)
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='paper_picks'").fetchone()
    have = {r[1] for r in con.execute("PRAGMA table_info(paper_picks)")} if has else set()
    sel = ", ".join(c if c in have else f"NULL AS {c}" for c in PICK_FIELDS)
    picks = [dict(zip(PICK_FIELDS, r)) for r in con.execute(
        f"SELECT {sel} FROM paper_picks ORDER BY game_start")] if has else []
    for p in picks:
        p["mtype"] = p["mtype"] or "moneyline"
        p["track"] = p["track"] or "main"
    xpicks = [p for p in picks if p["track"] != "main"]
    picks = [p for p in picks if p["track"] == "main"]
    settled = [p for p in picks if p["status"] == "settled"]
    logged = [p for p in picks if not (p["status"] or "").startswith("skipped")]
    board = [dict(zip(["cid", "mt", "event", "league", "game", "l0", "l1", "start", "a0", "a1", "n0", "n1", "fired",
                       "t_fire"], r))
             for r in con.execute("""SELECT condition_id, mtype, event_id, league, game, label0, label1, game_start,
                 a0, a1, n0, n1, fired_side, t_fire FROM board WHERE game_start > ? ORDER BY game_start, game""", (now,))]

    today = datetime.fromtimestamp(now, tz).date()
    todays = [p for p in picks if datetime.fromtimestamp(p["game_start"], tz).date() == today]
    # spreads/totals can log several skipped lines for one game: show the real pick if there is one, else one skip
    real = {(p["event_id"], p["mtype"]) for p in todays if not p["status"].startswith("skipped")}
    seen, keep = set(), []
    for p in sorted(todays, key=lambda p: p["t_detected"] or 0):
        g = (p["event_id"], p["mtype"])
        if p["status"].startswith("skipped") and (g in real or g in seen):
            continue
        seen.add(g)
        keep.append(p)
    todays = keep
    picked = {(p["event_id"], p["mtype"]) for p in picks}
    for b in board:      # fired, but the rule's short wait isn't over: shown now, logged on the next run
        if b["fired"] is not None and (b["event"], b["mt"]) not in picked and b["mt"] in keys:
            s = b["fired"]
            todays.append(dict(mtype=b["mt"], league=b["league"], game=b["game"], label=b["l1"] if s else b["l0"],
                               other_label=b["l0"] if s else b["l1"], game_start=b["start"],
                               agree=b["a1"] if s else b["a0"], oppose=b["n0"] if s else b["n1"], status="pending"))
    todays.sort(key=lambda p: (p["game_start"], TYPE_ORDER.index(p["mtype"])))

    res = [result_of(p) for p in settled]
    pnl = sum(p["pnl"] for p in settled)
    roi = pnl / (len(settled) * C.STAKE) if settled else None
    cur, best = streaks(res)
    lv, nxt = level_for(len(settled))

    A = [f"""<header><div><h1>🎯 Sharp Consensus</h1>
<div class='muted'>{today:%A, %B %-d} · updated {datetime.fromtimestamp(now, tz):%-I:%M %p} ET · paper money only, no real bets</div></div>
<div class='level'><span class='lv-ico'>{lv[2]}</span><div><div class='muted'>Level</div><b>{lv[1]}</b></div></div></header>"""]
    if stale:
        A.append(f"<div class='banner'>⚠ This month's expert list hasn't been rebuilt yet: picks use the "
                 f"{datetime.fromtimestamp(stale, tz):%B} list. Live results from these days are flagged.</div>")
    A.append("<section class='tiles'>"
             + tile("Record", record_of(settled), "wins – losses, all bet types")
             + tile("Paper profit", fmt_money(pnl) if settled else "$0", f"$100 per pick · {len(settled)} settled",
                    "pos" if pnl > 0 else "neg" if pnl < 0 else "")
             + tile("Return", fmt_pct(roi) if roi is not None else "—", "profit ÷ money bet")
             + tile("Streak", f"🔥 {cur} W" if cur > 0 else f"🧊 {-cur} L" if cur < 0 else "—", f"best win run: {best}")
             + "</section>")

    A.append("<section><h2>Today's picks</h2>")
    if todays:
        A.append("<div class='cards'>" + "".join(pick_card(p, tz, N) for p in todays) + "</div>")
    else:
        nxt_game = board[0]["start"] if board else None
        A.append("<div class='empty'><div class='big'>No picks yet today</div><div class='muted'>A pick appears when "
                 "enough of the top bettors are on the same side and almost none on the other (rules at the bottom). "
                 "Most show up 1–3 hours before the game."
                 + (f" Next game: {datetime.fromtimestamp(nxt_game, tz):%-I:%M %p} ET." if nxt_game else "")
                 + "</div></div>")
    A.append("</section>")

    if exps:
        A.append(experimental_section(con, exps, xpicks, now, tz))

    hot = []
    for b in board:
        if b["fired"] is not None or b["mt"] not in keys:
            continue
        K, M = keys[b["mt"]][6], keys[b["mt"]][7]
        s = 0 if b["a0"] >= b["a1"] else 1
        n_on, n_vs = (b["a1"], b["n0"]) if s else (b["a0"], b["n1"])
        if n_on >= max(2, K - 3):
            hot.append((n_on / K, b, s, n_on, n_vs, K, M))
    hot.sort(key=lambda h: (-h[0], h[1]["start"]))
    A.append("<section><h2>🔥 Heating up <span class='muted'>(not picks yet)</span></h2>")
    if hot:
        A.append("<div class='hot'>")
        for _, b, s, n_on, n_vs, K, M in hot[:10]:
            lab, opp = (b["l1"], b["l0"]) if s else (b["l0"], b["l1"])
            block = (f"<span class='warn'>blocked: {n_vs} on {esc(opp)} (max {M})</span>" if n_vs > M
                     else f"{K - n_on} more needed")
            A.append(f"<div class='hot-row'><span>{LEAGUE_ICON.get(b['league'], '')} "
                     f"{datetime.fromtimestamp(b['start'], tz):%-I:%M %p}</span>"
                     f"<span><span class='tag t-{b['mt']}'>{TYPE_NAME[b['mt']]}</span> <b>{esc(lab)}</b>"
                     + (f" <span class='muted'>· {esc(b['game'])}</span>" if b["mt"] != "moneyline"
                        else f" <span class='muted'>vs {esc(opp)}</span>")
                     + f"</span><span class='pips' title='{n_on} of {K} needed'>{pips(min(n_on, K), K)} {n_on}/{K}</span>"
                       f"<span class='muted'>{block}</span></div>")
        A.append("</div>")
    else:
        A.append("<p class='muted'>No game is close to a pick yet.</p>")
    if board:
        games = {}
        for b in board:
            games.setdefault(b["event"], {"start": b["start"], "league": b["league"], "game": b["game"]})[b["mt"]] = b
            if b["mt"] == "moneyline":
                games[b["event"]]["game"] = b["game"]
        A.append(f"<details><summary>All of today's remaining games ({len(games)})</summary><table><tr><th>Time</th>"
                 "<th>Game</th>" + "".join(f"<th>{TYPE_NAME[t]}</th>" for t in types) + "</tr>")
        for g in sorted(games.values(), key=lambda g: g["start"]):
            cells = []
            for t in types:
                b = g.get(t)
                if not b:
                    cells.append("<td class='muted'>–</td>")
                    continue
                s = 0 if b["a0"] >= b["a1"] else 1
                lab, n_on, n_vs = (b["l1"], b["a1"], b["n0"]) if s else (b["l0"], b["a0"], b["n1"])
                cells.append(f"<td>{esc(lab)} <b>{n_on}</b>·{n_vs}</td>" if n_on else "<td class='muted'>0·0</td>")
            A.append(f"<tr><td>{datetime.fromtimestamp(g['start'], tz):%-I:%M %p}</td>"
                     f"<td>{LEAGUE_ICON.get(g['league'], '')} {esc(g['game'])}</td>{''.join(cells)}</tr>")
        A.append("</table><p class='muted'>Each cell: the side with the most top bettors, then <b>on it</b>·against it."
                 " For spreads and over/unders, the line with the most agreement.</p></details>")
    A.append("</section>")

    A.append("<section><h2>Scorecard by bet type</h2><div class='types'>")
    for t in types:
        st = [p for p in settled if p["mtype"] == t]
        tp = sum(p["pnl"] for p in st)
        ex = appr[t].get("expect") or {}
        exp_txt = (f"Backtest: {fmt_pct(ex['roi'])} (range {fmt_pct(ex['ci'][0], 0)} to {fmt_pct(ex['ci'][1], 0)})"
                   if ex.get("roi") is not None and ex.get("ci") else "Backtest: not run")
        pct = min(1.0, len(st) / PROOF_PICKS)
        A.append(f"<div class='tcard'><div class='card-top'><span class='tag t-{t}'>{TYPE_NAME[t]}</span>"
                 f"<span class='muted'>{len(st)} of {PROOF_PICKS} picks</span></div>"
                 f"<div class='trow'><span class='val sm'>{record_of(st)}</span>"
                 f"<span class='val sm {'pos' if tp > 0 else 'neg' if tp < 0 else ''}'>{fmt_money(tp) if st else '$0'}</span>"
                 f"<span class='val sm'>{fmt_pct(tp / (len(st) * C.STAKE)) if st else '—'}</span></div>"
                 f"<div class='meter'><div class='fill' style='width:{pct * 100:.1f}%'></div></div>"
                 f"<div class='muted'>{esc(exp_txt)}"
                 + (f" · {esc(appr[t]['verdict'])}" if appr[t].get("verdict") else "") + "</div></div>")
    A.append("</div><p class='muted'>The bar is the proof meter: it takes roughly 200 picks per bet type before a real "
             f"edge can be told apart from a lucky run. Level up by collecting picks: "
             + " → ".join(f"{lv_[2]} {lv_[1]} ({lv_[0]})" for lv_ in LEVELS)
             + (f". Next: {nxt[2]} {nxt[1]} at {nxt[0]} settled picks." if nxt else ".") + "</p></section>")

    A.append("<section><h2>Badges</h2><div class='badges'>")
    for ico, name, desc, got in badges(settled, logged, tz):
        A.append(f"<div class='badge {'got' if got else 'locked'}'><div class='b-ico'>{ico if got else '🔒'}</div>"
                 f"<div><b>{name}</b><div class='muted'>{desc}</div></div></div>")
    A.append("</div></section>")

    if len(settled) >= 2:
        series = []
        for i, t in enumerate(types):
            st = [p for p in settled if p["mtype"] == t]
            if len(st) >= 1:
                cum, pts = 0.0, [(0, 0.0)]
                for j, p in enumerate(st, 1):
                    cum += p["pnl"]
                    pts.append((j, cum))
                series.append((TYPE_NAME[t], f"var(--s{i + 1})", pts))
        A.append("<section><h2>Paper profit over time</h2>"
                 + line_chart(series, "pick #", "profit ($)", lambda v: f"{v:.0f}", lambda v: f"${v:,.0f}", height=240)
                 + "</section>")

    recent = [p for p in reversed(picks) if p["status"] == "settled"][:15]
    if recent:
        A.append("<section><h2>Recent results</h2><table><tr><th>Day</th><th>Bet</th><th>Price</th><th>Result</th></tr>")
        for p in recent:
            A.append(f"<tr><td>{datetime.fromtimestamp(p['game_start'], tz):%b %-d}</td>"
                     f"<td><span class='tag t-{p['mtype']}'>{TYPE_NAME[p['mtype']]}</span> "
                     f"{LEAGUE_ICON.get(p['league'], '')} {esc(p['label'])} <span class='muted'>· {esc(p['game'])}</span>{late(p)}</td>"
                     f"<td>{p['entry_price'] * 100:.0f}¢</td><td>{chip(p)}</td></tr>")
        A.append("</table></section>")

    A.append("<section class='rules'><h2>The rules, in one line each</h2><ul>")
    for t in types:
        X, score, scope, Nn, y, w, K, M, dmin, band = keys[t]
        who = "all bet types" if str(score).endswith("@any") else TYPE_NAME[t].lower() + " bets"
        bt = f", price {band[0] * 100:.0f}¢–{band[1] * 100:.0f}¢" if band else ""
        A.append(f"<li><b>{TYPE_NAME[t]}:</b> bet the side when <b>{K}+</b> of the top {Nn} bettors (ranked on their "
                 f"last {X} months of {who}) are on it and <b>at most {M}</b> on the other side{bt}. One per game.</li>")
    A.append("</ul><p class='muted'>Paper tracking only: nothing is ever bet for real. Picks are checked about once an "
             "hour, so entry prices can differ from the backtest's (which entered 1–60 minutes after the signal). "
             "Times are Eastern.</p></section>")

    page = PAGE.replace("{body}", "\n".join(A))
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / "picks.html"
    out.write_text(page)
    return out


def experimental_section(con, exps, xpicks, now, tz):
    """Experimental tracks: own picks and record, clearly separated from the main rules."""
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='board_x'").fetchone()
    xb = {}
    if has:
        for r in con.execute("""SELECT track, condition_id, mtype, event_id, league, game, label0, label1, game_start,
                a0, a1, n0, n1, fired_side, note FROM board_x WHERE game_start > ?""", (now,)):
            xb.setdefault(r[0], []).append(dict(zip(["track", "cid", "mt", "event", "league", "game", "l0", "l1",
                                                      "start", "a0", "a1", "n0", "n1", "fired", "note"], r)))
    today = datetime.fromtimestamp(now, tz).date()
    A = ["<section class='exp'><h2>🧪 Experimental tracks <span class='muted'>(not proven, kept separate)</span></h2>"
         "<p class='muted'><b>Your rule</b> (all bet types): a list is \"on\" a side when 7+ of its top 200 agree with at "
         "most 1 against. Only one list on → take that side. Both lists on the same side → fade it (take the other "
         "side). Lists on opposite sides → no pick. Decided at the last hourly check before tip-off. "
         "<b>Sharps</b> = bettors who consistently get better prices than where the line closes. <b>Highest "
         "return</b> = best return % over the last 3 months. The single-list cards below show what each list "
         "did on its own. Backtests use all past games and many settings were tried: leads, not proof.</p>"
         ]
    mine_ids = {x["id"] for x in exps if x.get("list") == "combo"}
    ms = [p for p in xpicks if p["track"] in mine_ids and p["status"] == "settled"]
    if mine_ids:
        mp = sum(p["pnl"] for p in ms)
        A.insert(1, "<div class='tiles'>"
                 + tile("Your rule: record", record_of(ms), "all bet types together")
                 + tile("Your rule: profit", fmt_money(mp) if ms else "$0", f"$100 per pick · {len(ms)} settled",
                        "pos" if mp > 0 else "neg" if mp < 0 else "")
                 + tile("Your rule: return", fmt_pct(mp / (len(ms) * C.STAKE)) if ms else "—", "profit ÷ money bet")
                 + "</div>")
    A.append("<div class='types'>")
    for x in exps:
        X, score, scope, N, y, w, K, M, dmin, band = x["key"]
        mine = [p for p in xpicks if p["track"] == x["id"]]
        st = [p for p in mine if p["status"] == "settled"]
        tp = sum(p["pnl"] for p in st)
        ex = x.get("expect") or {}
        exp_txt = (f"Backtest: {ex['picks']} picks, {fmt_pct(ex['roi'])} (range {fmt_pct(ex['ci'][0], 0)} to "
                   f"{fmt_pct(ex['ci'][1], 0)})" if ex.get("picks") else "Backtest: too few picks")
        tod = [p for p in mine if datetime.fromtimestamp(p["game_start"], tz).date() >= today
               and not p["status"].startswith("skipped")]
        A.append(f"<div class='tcard'><div class='card-top'><span class='tag t-{x['mtype']}'>{TYPE_NAME[x['mtype']]}</span>"
                 f"<b>{esc(x['label'])}</b></div><div class='trow'><span class='val sm'>{record_of(st)}</span>"
                 f"<span class='val sm {'pos' if tp > 0 else 'neg' if tp < 0 else ''}'>{fmt_money(tp) if st else '$0'}</span>"
                 f"<span class='val sm'>{fmt_pct(tp / (len(st) * C.STAKE)) if st else '—'}</span></div>")
        combo = x.get("list") == "combo"
        if combo:
            exp_txt = "Your own test: live results only."
        for p in tod:
            if p.get("why") == "fade":
                who, ico = f"FADE: both lists on {esc(p['other_label'])} ({p['oppose']} bettors)", "🔄"
            else:
                who, ico = f"{p['agree']} on it, {p['oppose']} against", "✅"
            if combo and p.get("why") in ("sharps", "return"):
                who = f"{'Sharps' if p['why'] == 'sharps' else 'Return'} list: {who}"
            A.append(f"<div class='xpick'>{ico} <b>{take_text(p)}</b> <span class='muted'>· "
                     f"{datetime.fromtimestamp(p['game_start'], tz):%-I:%M %p} · {who}</span></div>")
        if combo:
            for p in mine:
                if p["status"] == "skipped_split" and datetime.fromtimestamp(p["game_start"], tz).date() >= today:
                    A.append(f"<div class='muted'>🚫 No pick · {esc(p['game'])}: lists on opposite sides</div>")
            done = {p["condition_id"] for p in mine}
            for b in sorted(xb.get(x["id"], []), key=lambda b: b["start"]):
                if b["fired"] is not None and b["cid"] not in done:
                    why, txt = (b["note"] or "|").split("|", 1)
                    lab = b["l1"] if b["fired"] else b["l0"]
                    plan = ("no pick (split)" if why == "split" else f"fade → {lab}" if why == "fade"
                            else f"take {lab}")
                    A.append(f"<div class='muted'>⏳ {esc(b['game'])} {datetime.fromtimestamp(b['start'], tz):%-I:%M %p}"
                             f": {esc(txt)} → {esc(plan)} (locks ~1 h before tip-off)</div>")
        close = []
        for b in xb.get(x["id"], []):
            s = 0 if b["a0"] >= b["a1"] else 1
            on, vs = (b["a1"], b["n0"]) if s else (b["a0"], b["n1"])
            if on >= 3 and b["fired"] is None:
                close.append((on, vs, s, b))
        close.sort(key=lambda c: (-c[0], c[1], c[3]["start"]))
        for on, vs, s, b in close[:3]:
            lab = b["l1"] if s else b["l0"]
            note = f"blocked: {vs} against" if vs > M else f"{K - on} more needed"
            if combo:
                lab, note = (b["note"] or "|").split("|", 1)[1], "nobody at 7:1 yet"
            A.append(f"<div class='muted'>{pips(min(on, K), K)} {on}/{K} {esc(lab)} · "
                     f"{datetime.fromtimestamp(b['start'], tz):%-I:%M %p} · {note}</div>")
        if not tod and not close:
            A.append("<div class='muted'>No game close yet.</div>")
        past = sorted((p for p in st if datetime.fromtimestamp(p["game_start"], tz).date() < today),
                      key=lambda p: -p["game_start"])
        if past:
            A.append("<div class='muted'><b>Recent:</b></div>")
        for p in past[:4]:
            A.append(f"<div class='muted'>{'✅' if result_of(p) == 'W' else '❌' if result_of(p) == 'L' else '↔'} "
                     f"{esc(p['label'])} {fmt_money(p['pnl'])} · {datetime.fromtimestamp(p['game_start'], tz):%b %-d}"
                     f"{late(p)}</div>")
        A.append(f"<div class='muted'>{esc(exp_txt)}</div></div>")
    A.append("</div></section>")
    return "".join(A)


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My Rule picks</title>
<meta name="claude:search" content="A daily sports picks board that flags a bet when many top Polymarket bettors agree on the same side of a basketball or football game. Shows today's pick cards, games close to a pick, and a game-style scoreboard with record, paper profit, streaks, levels and badges. Paper tracking only; also known as a consensus picks tracker or betting scoreboard.">
<style>
.viz-root { color-scheme: light; --surface-1:#ffffff; --surface-2:#f6f6f6; --text-primary:#191919;
  --text-secondary:#666666; --grid:#e6e6e6; --border:#dddddd;
  --s1:#257de0; --s2:#f47230; --s3:#00b894; --s4:#f2a600; --win:#00875f; --loss:#c43d0b; --warn:#a15c00; }
@media (prefers-color-scheme: dark) { :root:where(:not([data-theme="light"])) .viz-root { color-scheme: dark;
  --surface-1:#191919; --surface-2:#222222; --text-primary:#efefef; --text-secondary:#9c9c9c; --grid:#2e2e2e;
  --border:#383838; --s1:#338ced; --s2:#e76624; --s3:#00a888; --s4:#d28e05; --win:#2fd0a0; --loss:#ff8a5c; --warn:#fbb315; } }
:root[data-theme="dark"] .viz-root { color-scheme: dark;
  --surface-1:#191919; --surface-2:#222222; --text-primary:#efefef; --text-secondary:#9c9c9c; --grid:#2e2e2e;
  --border:#383838; --s1:#338ced; --s2:#e76624; --s3:#00a888; --s4:#d28e05; --win:#2fd0a0; --loss:#ff8a5c; --warn:#fbb315; }
body { margin:0; } html { background:#ffffff; } :root[data-theme="dark"] { background:#191919; }
.viz-root { background:var(--surface-1); color:var(--text-primary); font:16px/1.5 system-ui,-apple-system,sans-serif;
  max-width:880px; margin:0 auto; padding:20px; min-height:100vh; box-sizing:border-box; }
header { display:flex; justify-content:space-between; align-items:center; gap:12px; }
h1 { font-size:28px; margin:0; } h2 { font-size:19px; margin:28px 0 10px; }
.muted { color:var(--text-secondary); font-size:13.5px; font-weight:normal; }
.banner { margin-top:14px; padding:10px 14px; border-radius:10px; background:var(--surface-2); color:var(--warn);
  border:1px solid var(--warn); font-size:14px; }
.refresh { margin-left:6px; font:inherit; font-size:13px; padding:3px 10px; border-radius:8px; border:1px solid var(--border);
  background:var(--surface-2); color:var(--text-primary); cursor:pointer; }
.level { display:flex; align-items:center; gap:8px; background:var(--surface-2); border:1px solid var(--border);
  border-radius:12px; padding:6px 14px; } .lv-ico { font-size:28px; }
.tiles { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-top:18px; }
.tile { background:var(--surface-2); border:1px solid var(--border); border-radius:12px; padding:10px 14px; }
.val { font-size:26px; font-weight:700; font-variant-numeric:tabular-nums; } .val.sm { font-size:20px; }
.val.pos { color:var(--win); } .val.neg { color:var(--loss); }
.tag { font-size:11.5px; font-weight:700; letter-spacing:.02em; text-transform:uppercase; padding:2px 7px;
  border-radius:6px; color:#fff; white-space:nowrap; }
.t-moneyline { background:var(--s1); } .t-spreads { background:var(--s2); } .t-totals { background:var(--s3); }
.cards { display:grid; gap:12px; }
.card { border:1px solid var(--border); border-left:6px solid var(--s1); border-radius:12px; padding:14px 16px;
  background:var(--surface-1); }
.card.won { border-left-color:var(--win); } .card.lost { border-left-color:var(--loss); }
.card.dim { opacity:.7; border-left-color:var(--border); }
.card-top { display:flex; justify-content:space-between; align-items:center; gap:8px; font-size:13.5px;
  color:var(--text-secondary); }
.take { font-size:22px; margin:6px 0 2px; } .price { font-size:16px; } .payout { margin:4px 0; }
.sharps { margin-top:8px; padding-top:8px; border-top:1px dashed var(--border); font-size:14px; }
.moved { margin-top:6px; padding:6px 10px; border-radius:8px; background:var(--surface-2); color:var(--warn); font-size:14px; }
.chip { font-size:12.5px; font-weight:700; padding:3px 10px; border-radius:999px; border:1px solid var(--border);
  white-space:nowrap; }
.c-win { color:var(--win); border-color:var(--win); } .c-loss { color:var(--loss); border-color:var(--loss); }
.c-live { color:var(--s1); border-color:var(--s1); } .c-dim { color:var(--text-secondary); }
.empty { background:var(--surface-2); border-radius:12px; padding:18px; text-align:center; }
.empty .big { font-size:20px; font-weight:700; margin-bottom:4px; }
.hot { display:grid; gap:6px; }
.hot-row { display:grid; grid-template-columns:80px 1fr 140px 170px; gap:10px; align-items:center;
  background:var(--surface-2); border-radius:10px; padding:8px 12px; font-size:14.5px; }
.pip { display:inline-block; width:11px; height:11px; border-radius:50%; border:1.5px solid var(--s4); margin-right:3px;
  vertical-align:-1px; } .pip.on { background:var(--s4); }
.warn { color:var(--warn); }
details { margin-top:10px; } summary { cursor:pointer; color:var(--text-secondary); }
table { border-collapse:collapse; font-size:14px; width:100%; margin-top:6px; }
th,td { border-bottom:1px solid var(--border); padding:6px 8px; text-align:left; vertical-align:top; }
th { color:var(--text-secondary); font-weight:600; }
.types { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; }
.tcard { border:1px solid var(--border); border-radius:12px; padding:10px 14px; background:var(--surface-2); }
.trow { display:flex; justify-content:space-between; margin:6px 0; }
.meter { height:12px; background:var(--surface-1); border:1px solid var(--border); border-radius:999px; margin:6px 0; }
.meter .fill { height:100%; background:var(--s3); border-radius:999px; min-width:4px; }
.badges { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; }
.badge { display:flex; gap:10px; align-items:center; border:1px solid var(--border); border-radius:10px; padding:8px 12px; }
.badge.locked { opacity:.5; } .badge.got { background:var(--surface-2); border-color:var(--s4); }
.b-ico { font-size:26px; width:34px; text-align:center; }
.rules { margin-top:30px; } .rules li { margin-bottom:6px; }
svg { width:100%; height:auto; } svg .grid { stroke:var(--grid); stroke-width:1; } svg .zero { stroke:var(--text-secondary); stroke-width:1; }
svg .tick,svg .axis,svg .lbl { fill:var(--text-secondary); font-size:12px; } svg .lbl { fill:var(--text-primary); }
svg .pt { stroke:var(--surface-1); stroke-width:2; }
@media (max-width:640px) { .tiles, .badges { grid-template-columns:repeat(2,1fr); } .types { grid-template-columns:1fr; } .badge { padding:6px 8px; } .b-ico { font-size:22px; width:26px; }
  .hot-row { grid-template-columns:1fr 1fr; } .take { font-size:19px; } }
</style></head><body><div class="viz-root">
{body}
</div>
<script>
function tick() { const now = Date.now() / 1000;
  document.querySelectorAll('.cd').forEach(el => { const s = +el.dataset.t - now;
    if (s <= 0) { el.textContent = 'now'; return; }
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    el.textContent = 'in ' + (h ? h + 'h ' : '') + m + 'm'; });
  document.querySelectorAll('.ago').forEach(el => { const m = Math.max(0, Math.round((now - +el.dataset.t) / 60));
    el.textContent = m < 1 ? 'just now' : m < 60 ? m + ' min ago' : Math.floor(m / 60) + ' h ' + (m % 60) + ' min ago'; }); }
tick(); setInterval(tick, 30000);
</script></body></html>"""
