"""Picks page: reports/picks.html, rebuilt by every `tracker run` (or `tracker dashboard`).

Simple view of today's picks plus a game-style scoreboard (record, streaks, levels, badges).
Paper money only. Reads SQLite tables `paper_picks` and `board`; makes no API calls.
"""
import html
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config as C
from .core import bet_pnl
from .report import line_chart

LEVELS = [(0, "Tryouts", "🧢"), (10, "Rookie", "🌱"), (25, "Starter", "🏀"), (50, "All-Star", "⭐"),
          (100, "MVP", "🏆"), (200, "Hall of Fame", "👑")]
PROOF_PICKS = 200        # roughly how many picks before a ~+17% edge stands out from luck (≈2 standard errors)
LEAGUE_ICON = {"nba": "🏀", "cbb": "🏀", "nfl": "🏈", "cfb": "🏈"}
LEAGUE_NAME = {"nba": "NBA", "cbb": "College hoops", "nfl": "NFL", "cfb": "College football"}

BOARD_SQL = """CREATE TABLE IF NOT EXISTS board (
    condition_id TEXT PRIMARY KEY, league TEXT, question TEXT, out0 TEXT, out1 TEXT, game_start INTEGER,
    a0 INTEGER, a1 INTEGER, n0 INTEGER, n1 INTEGER, fired_side INTEGER, t_fire INTEGER, updated_at INTEGER)"""


def esc(s):
    return html.escape(str(s if s is not None else ""))


def result_of(p):
    """'W', 'L' or 'P' (push / 50-50 refund) for a settled pick."""
    if p["payout"] is None:
        return None
    return "W" if p["payout"] >= 0.99 else "L" if p["payout"] <= 0.01 else "P"


def streaks(results):
    cur = best = run = 0
    for r in results:
        if r == "W":
            run += 1
            best = max(best, run)
        elif r == "L":
            run = 0
    last = [r for r in results if r != "P"]
    if last:
        s = last[-1]
        n = 0
        for r in reversed(last):
            if r != s:
                break
            n += 1
        cur = n if s == "W" else -n
    return cur, best


def level_for(n):
    cur = LEVELS[0]
    for lv in LEVELS:
        if n >= lv[0]:
            cur = lv
    nxt = next((lv for lv in LEVELS if lv[0] > n), None)
    return cur, nxt


def badges(settled, logged, tz):
    res = [result_of(p) for p in settled]
    wins = [p for p, r in zip(settled, res) if r == "W"]
    n = len(settled)
    run = best3 = 0
    for r in res:
        run = run + 1 if r == "W" else 0 if r == "L" else run
        best3 = max(best3, run)
    days = {}
    for p, r in zip(settled, res):
        days.setdefault(datetime.fromtimestamp(p["game_start"], tz).date(), []).append(r)
    sweep = any(len(v) >= 2 and all(r == "W" for r in v) for v in days.values())
    pnl = sum(p["pnl"] for p in settled)
    win_rate = len(wins) / n if n else 0
    implied = sum(p["entry_price"] for p in settled) / n if n else 0
    return [
        ("🎟️", "First Pick", "The experts agreed for the first time", len(logged) > 0),
        ("✅", "First Win", "A pick cashed", bool(wins)),
        ("🎩", "Hat Trick", "3 wins in a row", best3 >= 3),
        ("🐶", "Underdog Bite", "Won a pick priced 40¢ or less", any(p["entry_price"] <= 0.40 for p in wins)),
        ("🧹", "Clean Sweep", "2+ picks in one day, all won", sweep),
        ("📈", "Beat the Book", "After 25 picks, won more often than the prices implied", n >= 25 and win_rate > implied),
        ("💰", "In the Green at 50", "50 picks and still in profit", n >= 50 and pnl > 0),
        ("💯", "Century", "100 picks settled", n >= 100),
    ]


def fmt_money(v):
    return ("+" if v > 0 else "−" if v < 0 else "") + f"${abs(v):,.0f}"


def countdown(ts):
    return f"<span class='cd' data-t='{int(ts)}'></span>"


def pick_card(p, tz):
    lg = p["league"]
    when = datetime.fromtimestamp(p["game_start"], tz).strftime("%-I:%M %p %Z")
    other = esc(p["other"])
    head = (f"<div class='card-top'><span>{LEAGUE_ICON.get(lg, '🎯')} {LEAGUE_NAME.get(lg, lg.upper())} · {when}</span>"
            f"{chip(p)}</div>")
    when_txt = "" if p["status"] == "pending" else "When picked: "
    sharps = (f"<div class='sharps'>{when_txt}<b>{p['agree']}</b> of the top {p['N']} bettors are on {esc(p['outcome'])}"
              f" · <b>{p['oppose']}</b> on {other}</div>")
    if p["status"] == "pending":
        body = (f"<div class='take'>TAKE <b>{esc(p['outcome'])}</b> <span class='muted'>vs {other}</span></div>"
                f"<div class='muted'>The experts just agreed. The price gets locked in on the next check (1-minute wait rule).</div>")
        return f"<div class='card pick'>{head}{body}{sharps}</div>"
    if p["status"].startswith("skipped"):
        why = {"skipped_price_band": f"price was {p['entry_price'] * 100:.0f}¢, outside the 10¢–90¢ range we allow",
               "skipped_no_price": "no one was selling at the time we checked",
               "skipped_started": "the game had already started when we checked"}.get(p["status"], p["status"])
        return (f"<div class='card dim'>{head}<div class='take'>Pass on <b>{esc(p['outcome'])}</b>"
                f" <span class='muted'>vs {other}</span></div><div class='muted'>Signal fired, but we skipped it: {esc(why)}. "
                f"Doesn't count toward the record.</div>{sharps}</div>")
    price = p["entry_price"]
    win_amt = bet_pnl(price, 1.0, p["fee_rate"] or 0.0, C.STAKE)
    line = (f"<div class='take'>TAKE <b>{esc(p['outcome'])}</b> <span class='muted'>vs {other}</span></div>"
            f"<div class='price'>at <b>{price * 100:.0f}¢</b> "
            f"<span class='muted'>(the market gives them a {price:.0%} chance)</span></div>"
            f"<div class='payout'>Paper bet ${C.STAKE:.0f} → wins <b>{fmt_money(win_amt)}</b> if right, loses ${C.STAKE:.0f} if wrong</div>")
    if p["status"] == "open" and p["game_start"] > time.time():
        line += f"<div class='muted'>Starts {countdown(p['game_start'])}</div>"
    line += moved_note(p)
    return f"<div class='card pick {p['cls']}'>{head}{line}{sharps}</div>"


def moved_note(p):
    """Shown when top bettors moved after the pick. Informational: the pick stays (that is how it was backtested)."""
    an, on = p.get("agree_now"), p.get("oppose_now")
    if an is None or on is None or (on <= p["oppose"] and an >= p["agree"]):
        return ""
    return (f"<div class='moved'>⚠ Since the pick: now <b>{an}</b> top bettors on {esc(p['outcome'])}, "
            f"<b>{on}</b> on {esc(p['other'])}. The pick still stands (the backtest kept picks like this; "
            f"see DECISIONS.md, Dec 14).</div>")


def chip(p):
    st = p["status"]
    if st == "pending":
        return "<span class='chip c-live'>⏳ LOCKING IN</span>"
    if st.startswith("skipped"):
        return "<span class='chip c-dim'>⏭ SKIPPED</span>"
    if st == "open":
        live = p["game_start"] <= time.time()
        return "<span class='chip c-live'>" + ("🔴 IN PLAY" if live else "🟢 OPEN") + "</span>"
    r = result_of(p)
    return {"W": f"<span class='chip c-win'>✅ WON {fmt_money(p['pnl'])}</span>",
            "L": f"<span class='chip c-loss'>❌ LOST {fmt_money(p['pnl'])}</span>",
            "P": f"<span class='chip c-dim'>↔ PUSH {fmt_money(p['pnl'])}</span>"}[r]


def pips(n, k):
    return "".join("<i class='pip on'></i>" if i < n else "<i class='pip'></i>" for i in range(k))


def build(con, combo, now=None, expect=None):
    now = int(now or time.time())
    tz = ZoneInfo(C.TRACK_TZ)
    X, score, scope, N, y, w, K, M, dmin, band = combo["key"]
    con.execute(BOARD_SQL)
    cols = ["condition_id", "league", "question", "outcome", "side", "game_start", "entry_price", "fee_rate",
            "agree", "oppose", "status", "payout", "pnl", "agree_now", "oppose_now"]
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='paper_picks'").fetchone()
    have = {r[1] for r in con.execute("PRAGMA table_info(paper_picks)")} if has else set()
    sel = ", ".join(c if c in have else f"NULL AS {c}" for c in cols)
    picks = [dict(zip(cols, r)) for r in con.execute(
        f"SELECT {sel} FROM paper_picks ORDER BY game_start")] if has else []
    outs = {}
    for p in picks:
        o = con.execute("SELECT outcomes FROM markets WHERE condition_id=?", (p["condition_id"],)).fetchone()
        names = json.loads(o[0]) if o and o[0] else ["?", "?"]
        outs[p["condition_id"]] = names
        p["other"] = names[1 - p["side"]] if len(names) == 2 else "the other side"
        p["N"] = N
        r = result_of(p)
        p["cls"] = {"W": "won", "L": "lost"}.get(r, "")
    settled = [p for p in picks if p["status"] == "settled"]
    logged = [p for p in picks if not p["status"].startswith("skipped")]
    board = [dict(zip(["cid", "league", "question", "out0", "out1", "start", "a0", "a1", "n0", "n1", "fired", "t_fire"], r))
             for r in con.execute("""SELECT condition_id, league, question, out0, out1, game_start, a0, a1, n0, n1,
                 fired_side, t_fire FROM board WHERE game_start > ? ORDER BY game_start""", (now,))]

    today = datetime.fromtimestamp(now, tz).date()
    is_today = lambda ts: datetime.fromtimestamp(ts, tz).date() == today
    todays = [p for p in picks if is_today(p["game_start"])]
    logged_ids = {p["condition_id"] for p in picks}
    for b in board:   # fired but waiting out the delay: show it now, logged on the next run
        if b["fired"] is not None and b["cid"] not in logged_ids:
            s = b["fired"]
            todays.append(dict(condition_id=b["cid"], league=b["league"], question=b["question"],
                               outcome=b["out1"] if s else b["out0"], other=b["out0"] if s else b["out1"],
                               game_start=b["start"], agree=b["a1"] if s else b["a0"], oppose=b["n0"] if s else b["n1"],
                               status="pending", N=N, cls=""))
    todays.sort(key=lambda p: p["game_start"])

    # scoreboard
    res = [result_of(p) for p in settled]
    W, L, P = res.count("W"), res.count("L"), res.count("P")
    pnl = sum(p["pnl"] for p in settled)
    roi = pnl / (len(settled) * C.STAKE) if settled else None
    cur, best = streaks(res)
    streak_txt = (f"🔥 {cur} W" if cur > 0 else f"🧊 {-cur} L" if cur < 0 else "—")
    lv, nxt = level_for(len(settled))
    open_n = sum(1 for p in picks if p["status"] == "open")

    A = []
    A.append(f"""<header><div><h1>🎯 Sharp Consensus</h1>
<div class='muted'>{today:%A, %B %-d} · updated {datetime.fromtimestamp(now, tz):%-I:%M %p %Z} · paper money only, no real bets</div></div>
<div class='level'><span class='lv-ico'>{lv[2]}</span><div><div class='muted'>Level</div><b>{lv[1]}</b></div></div></header>""")

    A.append("<section class='tiles'>"
             + tile("Record", f"{W}–{L}" + (f"–{P}" if P else ""), "wins – losses")
             + tile("Paper profit", fmt_money(pnl) if settled else "$0", f"$100 per pick, {len(settled)} settled",
                    "pos" if pnl > 0 else "neg" if pnl < 0 else "")
             + tile("Return", f"{roi:+.1%}" if roi is not None else "—", "profit ÷ money bet")
             + tile("Streak", streak_txt, f"best win run: {best}")
             + "</section>")

    # today's picks
    A.append("<section><h2>Today's picks</h2>")
    if todays:
        A.append("<div class='cards'>" + "".join(pick_card(p, tz) for p in todays) + "</div>")
    else:
        nxt_game = board[0]["start"] if board else None
        A.append("<div class='empty'><div class='big'>No picks yet today</div><div class='muted'>"
                 f"A pick appears when <b>{K}+</b> of the top {N} bettors are on the same team and no more than "
                 f"<b>{M}</b> {'is' if M == 1 else 'are'} on the other. Most show up 1–3 hours before the game."
                 + (f" Next game: {datetime.fromtimestamp(nxt_game, tz):%-I:%M %p}." if nxt_game else "")
                 + "</div></div>")
    A.append("</section>")

    # heating up
    hot = []
    for b in board:
        if b["fired"] is not None:
            continue
        s = 0 if b["a0"] >= b["a1"] else 1
        n_on = b["a1"] if s else b["a0"]
        n_vs = b["n0"] if s else b["n1"]
        if n_on >= max(2, K - 3):
            hot.append((n_on, b, s, n_vs))
    hot.sort(key=lambda h: (-h[0], h[1]["start"]))
    A.append(f"<section><h2>🔥 Heating up <span class='muted'>(not picks yet)</span></h2>")
    if hot:
        A.append("<div class='hot'>")
        for n_on, b, s, n_vs in hot[:8]:
            team, opp = (b["out1"], b["out0"]) if s else (b["out0"], b["out1"])
            block = (f"<span class='warn'>blocked: {n_vs} on {esc(opp)} (max {M})</span>" if n_vs > M
                     else f"{K - n_on} more needed")
            A.append(f"<div class='hot-row'><span>{LEAGUE_ICON.get(b['league'], '')} "
                     f"{datetime.fromtimestamp(b['start'], tz):%-I:%M %p}</span>"
                     f"<span><b>{esc(team)}</b> <span class='muted'>vs {esc(opp)}</span></span>"
                     f"<span class='pips' title='{n_on} of {K} needed'>{pips(min(n_on, K), K)} {n_on}/{K}</span>"
                     f"<span class='muted'>{block}</span></div>")
        A.append("</div>")
    else:
        A.append(f"<p class='muted'>No game has {max(2, K - 3)}+ top bettors on one side yet.</p>")
    if board:
        A.append(f"<details><summary>All of today's remaining games ({len(board)})</summary><table>"
                 "<tr><th>Time</th><th>Game</th><th>Top bettors on each side</th></tr>")
        for b in board:
            A.append(f"<tr><td>{datetime.fromtimestamp(b['start'], tz):%-I:%M %p}</td>"
                     f"<td>{LEAGUE_ICON.get(b['league'], '')} {esc(b['question'])}</td>"
                     f"<td>{esc(b['out0'])} <b>{b['a0']}</b> · <b>{b['a1']}</b> {esc(b['out1'])}</td></tr>")
        A.append("</table></details>")
    A.append("</section>")

    # progress + badges
    pct = min(1.0, len(settled) / PROOF_PICKS)
    ppm = (expect or {}).get("picks_per_month")
    eta = ""
    if ppm and len(settled) < PROOF_PICKS:
        eta = f" At about {ppm:.0f} picks a month, that's roughly {(PROOF_PICKS - len(settled)) / ppm:.0f} more months."
    nxt_txt = f"Next level: {nxt[2]} {nxt[1]} at {nxt[0]} picks." if nxt else "Top level reached."
    A.append(f"""<section><h2>Is this real? The proof meter</h2>
<div class='meter'><div class='fill' style='width:{pct * 100:.1f}%'></div>
{''.join(f"<span class='tick' style='left:{lvl[0] / PROOF_PICKS * 100:.1f}%' title='{lvl[1]}'>{lvl[2]}</span>" for lvl in LEVELS[1:])}</div>
<p><b>{len(settled)} of {PROOF_PICKS}</b> picks settled. It takes about {PROOF_PICKS} picks before a real edge
can be told apart from a lucky run.{eta} {nxt_txt}</p>""")
    if expect:
        lo, hi = expect["ci"]
        live = f"Live so far: <b>{roi:+.1%}</b> over {len(settled)} picks." if settled else "No settled picks yet."
        A.append(f"<p class='muted'>Backtest expectation: about <b>{expect['roi']:+.1%}</b> return, but the honest range was "
                 f"{lo:+.0%} to {hi:+.0%} (could be zero). {live}</p>")
    A.append("</section>")

    A.append("<section><h2>Badges</h2><div class='badges'>")
    for ico, name, desc, got in badges(settled, logged, tz):
        A.append(f"<div class='badge {'got' if got else 'locked'}'><div class='b-ico'>{ico if got else '🔒'}</div>"
                 f"<div><b>{name}</b><div class='muted'>{desc}</div></div></div>")
    A.append("</div></section>")

    if len(settled) >= 2:
        cum, pts = 0.0, [(0, 0.0)]
        for i, p in enumerate(settled, 1):
            cum += p["pnl"]
            pts.append((i, cum))
        A.append("<section><h2>Paper profit over time</h2>"
                 + line_chart([("profit", "var(--s1)", pts)], "pick #", "profit ($)", lambda v: f"{v:.0f}",
                              lambda v: f"${v:,.0f}", height=240) + "</section>")

    recent = [p for p in reversed(picks) if p["status"] == "settled"][:15]
    if recent:
        A.append("<section><h2>Recent results</h2><table><tr><th>Day</th><th>Pick</th><th>Price</th><th>Result</th></tr>")
        for p in recent:
            A.append(f"<tr><td>{datetime.fromtimestamp(p['game_start'], tz):%b %-d}</td>"
                     f"<td>{LEAGUE_ICON.get(p['league'], '')} {esc(p['outcome'])} <span class='muted'>vs {esc(p['other'])}</span></td>"
                     f"<td>{p['entry_price'] * 100:.0f}¢</td><td>{chip(p)}</td></tr>")
        A.append("</table></section>")

    A.append(f"""<section class='rules'><h2>The rule, in one line</h2>
<p>Bet the side when <b>{K} or more</b> of the top {N} Polymarket bettors (ranked on the last {X} months of finished games)
are on it with a normal-or-bigger bet, <b>at most {M}</b> {'is' if M == 1 else 'are'} on the other side, the game starts today,
and the price is between {band[0] * 100:.0f}¢ and {band[1] * 100:.0f}¢. {open_n} pick(s) waiting on results.</p>
<p class='muted'>Paper tracking only: nothing is ever bet for real. The backtest did not prove an edge; this page is how we find out.</p></section>""")

    page = PAGE.replace("{body}", "\n".join(A))
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / "picks.html"
    out.write_text(page)
    return out


def tile(label, value, sub, cls=""):
    return (f"<div class='tile'><div class='muted'>{label}</div><div class='val {cls}'>{value}</div>"
            f"<div class='muted'>{sub}</div></div>")


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="300">
<title>Sharp Consensus · picks</title>
<style>
.viz-root { color-scheme: light; --surface-1:#ffffff; --surface-2:#f6f6f6; --text-primary:#191919;
  --text-secondary:#666666; --grid:#e6e6e6; --border:#dddddd;
  --s1:#257de0; --s2:#f47230; --s3:#00b894; --s4:#f2a600; --win:#00875f; --loss:#c43d0b; --warn:#a15c00; }
@media (prefers-color-scheme: dark) { :root:where(:not([data-theme="light"])) .viz-root { color-scheme: dark;
  --surface-1:#191919; --surface-2:#222222; --text-primary:#efefef; --text-secondary:#9c9c9c; --grid:#2e2e2e;
  --border:#383838; --s1:#338ced; --s2:#e76624; --s3:#00a888; --s4:#d28e05; --win:#2fd0a0; --loss:#ff8a5c; --warn:#fbb315; } }
body { margin:0; }
.viz-root { background:var(--surface-1); color:var(--text-primary); font:16px/1.5 system-ui,-apple-system,sans-serif;
  max-width:880px; margin:0 auto; padding:20px; min-height:100vh; box-sizing:border-box; }
header { display:flex; justify-content:space-between; align-items:center; gap:12px; }
h1 { font-size:28px; margin:0; } h2 { font-size:19px; margin:28px 0 10px; }
.muted { color:var(--text-secondary); font-size:13.5px; font-weight:normal; }
.level { display:flex; align-items:center; gap:8px; background:var(--surface-2); border:1px solid var(--border);
  border-radius:12px; padding:6px 14px; } .lv-ico { font-size:28px; }
.tiles { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-top:18px; }
.tile { background:var(--surface-2); border:1px solid var(--border); border-radius:12px; padding:10px 14px; }
.val { font-size:26px; font-weight:700; font-variant-numeric:tabular-nums; }
.val.pos { color:var(--win); } .val.neg { color:var(--loss); }
.cards { display:grid; gap:12px; }
.card { border:1px solid var(--border); border-left:6px solid var(--s1); border-radius:12px; padding:14px 16px;
  background:var(--surface-1); }
.card.won { border-left-color:var(--win); } .card.lost { border-left-color:var(--loss); }
.card.dim { opacity:.7; border-left-color:var(--border); }
.card-top { display:flex; justify-content:space-between; align-items:center; font-size:13.5px; color:var(--text-secondary); }
.take { font-size:22px; margin:6px 0 2px; } .price { font-size:16px; } .payout { margin:4px 0; }
.sharps { margin-top:8px; padding-top:8px; border-top:1px dashed var(--border); font-size:14px; }
.chip { font-size:12.5px; font-weight:700; padding:3px 10px; border-radius:999px; border:1px solid var(--border);
  white-space:nowrap; }
.c-win { color:var(--win); border-color:var(--win); } .c-loss { color:var(--loss); border-color:var(--loss); }
.c-live { color:var(--s1); border-color:var(--s1); } .c-dim { color:var(--text-secondary); }
.empty { background:var(--surface-2); border-radius:12px; padding:18px; text-align:center; }
.empty .big { font-size:20px; font-weight:700; margin-bottom:4px; }
.hot { display:grid; gap:6px; }
.hot-row { display:grid; grid-template-columns:90px 1fr 150px 180px; gap:10px; align-items:center;
  background:var(--surface-2); border-radius:10px; padding:8px 12px; font-size:14.5px; }
.pip { display:inline-block; width:11px; height:11px; border-radius:50%; border:1.5px solid var(--s2); margin-right:3px;
  vertical-align:-1px; } .pip.on { background:var(--s2); }
.warn { color:var(--warn); }
.moved { margin-top:6px; padding:6px 10px; border-radius:8px; background:var(--surface-2); color:var(--warn); font-size:14px; }
details { margin-top:10px; } summary { cursor:pointer; color:var(--text-secondary); }
table { border-collapse:collapse; font-size:14px; width:100%; margin-top:6px; }
th,td { border-bottom:1px solid var(--border); padding:6px 8px; text-align:left; }
th { color:var(--text-secondary); font-weight:600; }
.meter { position:relative; height:16px; background:var(--surface-2); border:1px solid var(--border); border-radius:999px;
  margin:18px 0 8px; } .meter .fill { height:100%; background:var(--s3); border-radius:999px; min-width:4px; }
.meter .tick { position:absolute; top:-22px; transform:translateX(-50%); font-size:15px; }
.badges { display:grid; grid-template-columns:repeat(2,1fr); gap:8px; }
.badge { display:flex; gap:10px; align-items:center; border:1px solid var(--border); border-radius:10px; padding:8px 12px; }
.badge.locked { opacity:.5; } .badge.got { background:var(--surface-2); border-color:var(--s4); }
.b-ico { font-size:26px; width:34px; text-align:center; }
.rules { margin-top:30px; }
svg { width:100%; height:auto; } svg .grid { stroke:var(--grid); stroke-width:1; } svg .zero { stroke:var(--text-secondary); stroke-width:1; }
svg .tick,svg .axis,svg .lbl { fill:var(--text-secondary); font-size:12px; } svg .lbl { fill:var(--text-primary); }
svg .pt { stroke:var(--surface-1); stroke-width:2; }
@media (max-width:640px) { .tiles { grid-template-columns:repeat(2,1fr); } .badges { grid-template-columns:1fr; }
  .hot-row { grid-template-columns:1fr 1fr; } .take { font-size:19px; } }
</style></head><body><div class="viz-root">
{body}
</div>
<script>
function tick() { const now = Date.now() / 1000;
  document.querySelectorAll('.cd').forEach(el => { const s = +el.dataset.t - now;
    if (s <= 0) { el.textContent = 'now'; return; }
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    el.textContent = 'in ' + (h ? h + 'h ' : '') + m + 'm'; }); }
tick(); setInterval(tick, 30000);
</script></body></html>"""
