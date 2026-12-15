"""Top 50 consensus tracker (read-only; never places orders, never uses keys). Kept apart from the main tracker.

  python -m pmc.top50 list    # rebuild the top-50 list now (run also does this when the list is > LIST_MAX_AGE old)
  python -m pmc.top50 run     # hourly: refresh list if stale, flag picks, settle finished ones, rebuild the page
  python -m pmc.top50 today   # same, printed, nothing logged
  python -m pmc.top50 page    # rebuild the page from saved picks (no API calls)

The rule, in one line: take the 50 Polymarket sports bettors with the best % return over the last 30 days; when
AGREE or more of them hold the same side of a game (any sport) and fewer hold the other side, paper-bet $100 on it.

How the list is built (Polymarket has no %-return board, so it is computed):
  1. Polymarket's sports profit board for the past month (`/v2/leaderboard?category=sports&time_period=month`):
     profit in USD and traded volume in SHARES per wallet. Scanned to rank LB_SCAN.
  2. Shares are turned into dollars with each wallet's own dollars-per-share over the same 30 days
     (`/v2/user-volume`, all categories): sports USD volume ~= sports shares x (all USD / all shares).
  3. Return = 30-day sports profit / 30-day sports USD volume. Wallets with less than MIN_VOLUME_USD of sports
     volume are left out (a $200 bettor who hit one long shot is not an expert).
  4. Top N by return.
Polymarket's "month" profit includes unsettled positions marked at today's price, so the list moves day to day.

How a bettor's side is read: their current open positions (`/v2/positions?user=`). A position counts if it cost at
least MIN_POSITION_FRAC x that bettor's median open position (and at least MIN_POSITION_USD); someone holding both
sides counts for the side with more money on it.

Which games: Polymarket sports markets of type game winner, spread or over/under (any league, including soccer and
esports) whose game starts in the next LOOKAHEAD_H hours and hasn't started. One pick per game per bet type; for
spreads/totals the line with the most agreement. A pick locks the first time the rule holds; entry price = best ask
in the public order book at that moment; $100 stake incl. the market's taker fee; settled from Polymarket's result.
"""
import argparse
import csv
import html
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from . import api
from . import config as C
from .core import bet_pnl

# ---------------- settings (fixed 2026-12-15, see DECISIONS.md) ----------------
N_TOP = 50                 # list size
AGREE = 10                 # this many of the list on one side ...
# ... and strictly more than on the other side (no other limit on the opposing count)
WINDOW_DAYS = 30
MIN_VOLUME_USD = 10_000    # 30-day sports volume needed to be ranked
MIN_TRADES = 10            # 30-day sports fills needed to be ranked (one lucky bet is not a track record)
MAX_FILLS = 5000           # more fills than this in 30 days = bot / market maker (main tracker's BOT_TOTAL_TRADES)
MIN_RETURN = 0.25          # board scan stops where profit < 25% of MIN_VOLUME_USD (the 50th is far above 25%)
FINALISTS = 400            # stage-1 estimates checked trade by trade
LIST_MAX_AGE = 20 * 3600   # rebuild the list once a day
MIN_POSITION_USD = 10.0
MIN_POSITION_FRAC = 0.5    # of the bettor's median open position (same idea as the main tracker's Y = 0.5)
POSITION_LOOKBACK_D = 30   # only positions that moved in the last 30 days (skips old unredeemed tickets)
LOOKAHEAD_H = 12           # games starting within this many hours
GAME_TYPES = {"moneyline": "Game winner", "spreads": "Spread", "totals": "Over/Under"}
TZ = ZoneInfo(C.TRACK_TZ)

STATE = C.ROOT / "tracker_state"
LIST_FILE = STATE / "top50_list.json"
PICKS_CSV = STATE / "top50_picks.csv"
PAGE_FILE = C.ROOT / "reports" / "top50.html"
COLS = ["condition_id", "event_id", "mtype", "sport", "game", "label", "other_label", "side", "token_id",
        "game_start", "t_detected", "entry_price", "fee_rate", "agree", "oppose", "wallets_agree", "wallets_oppose",
        "list_built", "status", "payout", "pnl", "settled_at", "agree_now", "oppose_now", "now_at"]
NUMERIC = {"side": int, "game_start": int, "t_detected": int, "entry_price": float, "fee_rate": float,
           "agree": int, "oppose": int, "list_built": int, "payout": float, "pnl": float, "settled_at": int,
           "agree_now": int, "oppose_now": int, "now_at": int}


# ------------------------------------------------------------------ the list

def sport_codes():
    """Polymarket sport codes (nba, epl, atp, cs2, ...). Sports event slugs start with one: 'nba-lal-bos-2026-12-15'."""
    codes = {s["sport"] for s in api.get(f"{C.GAMMA}/sports") or [] if s.get("sport")}
    return sorted(codes, key=len, reverse=True)      # longest first, so 'atp-doubles' wins over 'atp'


def is_sports(slug, codes):
    return any(slug == c or slug.startswith(c + "-") for c in codes)


def sports_trades(w, now, codes):
    """A wallet's last-30-day sports trading: (USD volume, number of fills, True if over MAX_FILLS)."""
    params = {"user": w, "start": now - WINDOW_DAYS * 86400, "end": now, "taker_only": "false", "limit": 1000}
    usd = n = seen = 0
    while True:
        j = api.get(f"{C.DATA_API}/v2/trades", params)
        for t in j.get("data") or []:
            seen += 1
            if t.get("proxy_wallet", w).lower() == w.lower() and is_sports(t.get("event_slug") or t.get("slug") or "", codes):
                usd += float(t["size"]) * float(t["price"])
                n += 1
        cur = (j.get("pagination") or {}).get("next_cursor")
        if not cur or seen > MAX_FILLS:
            return usd, n, seen > MAX_FILLS
        params = {"user": w, "start": now - WINDOW_DAYS * 86400, "end": now, "taker_only": "false", "cursor": cur}


def build_list(now=None, quiet=False):
    """Top N sports bettors by 30-day % return. Writes tracker_state/top50_list.json.
    Stage 1 (cheap, ~1 call per wallet): estimate each wallet's sports dollars from its shares and its overall
    dollars-per-share, keep the FINALISTS best estimates. Stage 2 (exact): total each finalist's real sports dollars
    from its trades, drop bots and near-inactive wallets, rank."""
    now = now or int(time.time())
    say = (lambda *a: None) if quiet else (lambda *a: print(*a, flush=True))
    rows, params = [], {"time_period": "month", "category": "sports", "sort_by": "PNL", "limit": 1000}
    while True:
        j = api.get(f"{C.DATA_API}/v2/leaderboard", params)
        rows += j.get("data") or []
        cur = (j.get("pagination") or {}).get("next_cursor")
        # the board is sorted by profit: once profit < MIN_RETURN x MIN_VOLUME_USD nobody further down can qualify
        if not cur or not rows or rows[-1]["pnl"] < MIN_RETURN * MIN_VOLUME_USD:
            break
        params = {"cursor": cur}
    # sports USD volume <= sports shares (a share never costs more than $1), so this drops nobody who could qualify
    cand = [r for r in rows if (r.get("pnl") or 0) >= MIN_RETURN * MIN_VOLUME_USD
            and (r.get("volume") or 0) >= MIN_VOLUME_USD]
    say(f"profit board: {len(rows)} wallets read, {len(cand)} could qualify")

    def estimate(r):
        try:
            v = api.get(f"{C.DATA_API}/v2/user-volume",
                        {"user": r["user_id"], "start": now - WINDOW_DAYS * 86400, "end": now})["data"]
            return r, r["pnl"] / (r["volume"] * min(v["volume_usdc"] / v["volume"], 1.0))
        except Exception:
            return r, None

    with ThreadPoolExecutor(8) as ex:
        est = [x for x in ex.map(estimate, cand) if x[1] is not None]
    est.sort(key=lambda x: -x[1])
    finalists = [r for r, _ in est[:FINALISTS]]
    say(f"stage 1: {len(est)} estimated, checking the best {len(finalists)} trade by trade")
    codes = sport_codes()

    def exact(r):
        try:
            return r, sports_trades(r["user_id"], now, codes)
        except Exception:
            return r, None

    with ThreadPoolExecutor(8) as ex:
        checked = list(ex.map(exact, finalists))
    ranked, dropped = [], {"bot": 0, "few_trades": 0, "low_volume": 0, "error": 0}
    for r, res in checked:
        if res is None:
            dropped["error"] += 1
            continue
        usd, n, capped = res
        why = "bot" if capped else "few_trades" if n < MIN_TRADES else "low_volume" if usd < MIN_VOLUME_USD else None
        if why:
            dropped[why] += 1
            continue
        ranked.append({"wallet": r["user_id"], "name": r.get("user_name") or "", "pnl": round(r["pnl"], 2),
                       "volume_usd": round(usd, 2), "trades": n, "roi": r["pnl"] / usd, "board_rank": r.get("rank")})
    ranked.sort(key=lambda x: -x["roi"])
    if len(ranked) < N_TOP:
        raise SystemExit(f"only {len(ranked)} wallets qualified ({dropped}); not replacing the list")
    out = {"built_at": now, "window_days": WINDOW_DAYS, "min_volume_usd": MIN_VOLUME_USD, "board_read": len(rows),
           "checked": len(finalists), "qualified": len(ranked), "dropped": dropped, "wallets": ranked[:N_TOP]}
    STATE.mkdir(exist_ok=True)
    LIST_FILE.write_text(json.dumps(out, indent=1) + "\n")
    say(f"top {N_TOP} of {len(ranked)} qualified (dropped {dropped}): 30-day returns "
        f"{100*ranked[0]['roi']:.0f}% .. {100*ranked[N_TOP - 1]['roi']:.0f}%")
    return out


def load_list(now, refresh=True):
    if LIST_FILE.exists():
        L = json.loads(LIST_FILE.read_text())
        if not refresh or now - L["built_at"] < LIST_MAX_AGE:
            return L
    return build_list(now)


# ------------------------------------------------------------------ positions -> sides

def wallet_positions(w, now):
    out, params = [], {"user": w, "status": "OPEN", "start": now - POSITION_LOOKBACK_D * 86400, "limit": 500,
                       "sort_by": "TIMESTAMP"}
    for _ in range(10):
        j = api.get(f"{C.DATA_API}/v2/positions", params)
        out += j.get("data") or []
        cur = (j.get("pagination") or {}).get("next_cursor")
        if not cur:
            break
        params = {"user": w, "cursor": cur}
    return out


def gamma_markets(cids, closed=None):
    out, cids = {}, list(dict.fromkeys(cids))
    for i in range(0, len(cids), 50):
        params = [("condition_ids", c) for c in cids[i:i + 50]] + [("limit", 100)]
        if closed is not None:
            params.append(("closed", "true" if closed else "false"))
        for m in api.get(f"{C.GAMMA}/markets", params) or []:
            out[m["conditionId"]] = m
    return out


def ts(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")             # Gamma: '2026-08-03 13:00:00+00' or ISO with Z
    if s.endswith("+00"):
        s += ":00"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return None


def market_info(m):
    ev = (m.get("events") or [{}])[0]
    outs = json.loads(m.get("outcomes") or "[]")
    toks = json.loads(m.get("clobTokenIds") or "[]")
    q = (m.get("question") or "").replace(" vs. ", " vs ")
    mt = m.get("sportsMarketType")
    if mt == "spreads" and m.get("line") is not None and len(outs) == 2:
        ln = float(m["line"])
        f = lambda v: f"{v:+g}".replace("-", "−")
        labels = [f"{outs[0]} {f(ln)}", f"{outs[1]} {f(-ln)}"]
    elif mt == "totals" and m.get("line") is not None and len(outs) == 2:
        labels = [f"{outs[0]} {float(m['line']):g}", f"{outs[1]} {float(m['line']):g}"]
    elif outs == ["Yes", "No"]:            # soccer-style "Will X win?" markets
        labels = [f"Yes · {q}", f"No · {q}"]
    else:
        labels = outs
    fs = m.get("feeSchedule") or {}
    return {"cid": m["conditionId"], "mtype": mt, "event_id": str(ev.get("id") or m.get("gameId") or m["conditionId"]),
            "sport": ev.get("seriesSlug") or "", "game": (ev.get("title") or q).replace(" vs. ", " vs "),
            "labels": labels, "tokens": toks, "start": ts(m.get("gameStartTime")),
            "fee": float(fs.get("rate") or 0) if m.get("feesEnabled") else 0.0}


def scan(L, now):
    """Count the list's sides on every upcoming game market. Returns {cid: info+counts}."""
    wallets = [w["wallet"] for w in L["wallets"]]
    with ThreadPoolExecutor(8) as ex:
        pos = dict(zip(wallets, ex.map(lambda w: wallet_positions(w, now), wallets)))
    cids = {p["condition_id"] for ps in pos.values() for p in ps}
    gm = gamma_markets(cids)
    games = {}
    for cid, m in gm.items():
        info = market_info(m)
        if (info["mtype"] in GAME_TYPES and info["start"] and now < info["start"] <= now + LOOKAHEAD_H * 3600
                and len(info["tokens"]) == 2 and not m.get("closed")):
            info.update(on=[[], []])
            games[cid] = info
    for w, ps in pos.items():
        costs = [p.get("entry_cost_usdc") or 0 for p in ps if (p.get("entry_cost_usdc") or 0) > 0]
        floor = max(MIN_POSITION_USD, MIN_POSITION_FRAC * statistics.median(costs)) if costs else MIN_POSITION_USD
        per = {}
        for p in ps:
            if p["condition_id"] in games and p.get("outcome_index") in (0, 1) and not p.get("redeemable"):
                per.setdefault(p["condition_id"], [0.0, 0.0])[p["outcome_index"]] += p.get("entry_cost_usdc") or 0
        for cid, (c0, c1) in per.items():
            side, net = (0, c0 - c1) if c0 >= c1 else (1, c1 - c0)
            if net >= floor:
                games[cid]["on"][side].append(w)
    for g in games.values():
        a, b = len(g["on"][0]), len(g["on"][1])
        g["side"] = 0 if a >= b else 1
        g["agree"], g["oppose"] = max(a, b), min(a, b)
        g["fires"] = g["agree"] >= AGREE and g["agree"] > g["oppose"]
    return games


# ------------------------------------------------------------------ picks

def load_picks():
    if not PICKS_CSV.exists():
        return []
    with open(PICKS_CSV, newline="") as fh:
        out = []
        for r in csv.DictReader(fh):
            for k, f in NUMERIC.items():
                r[k] = f(float(r[k])) if r.get(k) not in (None, "") else None
            out.append(r)
        return out


def save_picks(picks):
    with open(PICKS_CSV, "w", newline="") as fh:
        w = csv.DictWriter(fh, COLS)
        w.writeheader()
        for p in picks:
            w.writerow({k: ("" if p.get(k) is None else p[k]) for k in COLS})


def best_ask(token_id):
    try:
        b = api.get(f"{C.CLOB}/book", {"token_id": token_id})
    except Exception:
        return None
    asks = [float(a["price"]) for a in b.get("asks") or []]
    return min(asks) if asks else None


def log_new(picks, games, L, now):
    taken = {(p["event_id"], p["mtype"]) for p in picks if p["status"] in ("open", "settled")}
    seen = {p["condition_id"] for p in picks}
    by_cid = {p["condition_id"]: p for p in picks}
    for cid, g in games.items():               # keep "on it now" current for picks already made (display only)
        p = by_cid.get(cid)
        if p and p["status"] == "open":
            p["agree_now"], p["oppose_now"], p["now_at"] = len(g["on"][p["side"]]), len(g["on"][1 - p["side"]]), now
    new = []
    fired = sorted((g for g in games.values() if g["fires"] and g["cid"] not in seen),
                   key=lambda g: (-g["agree"], g["oppose"]))
    for g in fired:                             # most agreement first: that line is the game's pick
        k = (g["event_id"], g["mtype"])
        if k in taken:
            continue
        s = g["side"]
        price = best_ask(g["tokens"][s])
        rec = dict(condition_id=g["cid"], event_id=g["event_id"], mtype=g["mtype"], sport=g["sport"], game=g["game"],
                   label=g["labels"][s], other_label=g["labels"][1 - s], side=s, token_id=g["tokens"][s],
                   game_start=g["start"], t_detected=now, entry_price=price, fee_rate=g["fee"], agree=g["agree"],
                   oppose=g["oppose"], wallets_agree=json.dumps(g["on"][s]), wallets_oppose=json.dumps(g["on"][1 - s]),
                   list_built=L["built_at"], status="open" if price is not None else "skipped_no_price",
                   agree_now=g["agree"], oppose_now=g["oppose"], now_at=now)
        picks.append(rec)
        new.append(rec)
        if rec["status"] == "open":
            taken.add(k)
    return new


def settle(picks, now):
    open_ = [p for p in picks if p["status"] == "open" and p["game_start"] < now]
    if not open_:
        return []
    gm = gamma_markets([p["condition_id"] for p in open_], closed=True)
    done = []
    for p in open_:
        m = gm.get(p["condition_id"])
        if not m or not m.get("closed"):
            continue
        try:
            pay = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
        except ValueError:
            continue
        if len(pay) != 2 or not all(x in (0.0, 0.5, 1.0) for x in pay):
            continue
        p["payout"] = pay[p["side"]]
        p["pnl"] = bet_pnl(p["entry_price"], p["payout"], p["fee_rate"] or 0.0, C.STAKE)
        p["status"], p["settled_at"] = "settled", now
        done.append(p)
    return done


# ------------------------------------------------------------------ page

def esc(s):
    return html.escape(str(s if s is not None else ""))


def money(v):
    return ("+" if v > 0 else "−" if v < 0 else "") + f"${abs(v):,.0f}"


def sport_name(slug):
    return (slug or "sports").replace("-", " ").upper() if len(slug or "") <= 4 else (slug or "").replace("-", " ").title()


def page(picks, L, games, now):
    from .dashboard import PAGE as MAIN_PAGE
    css = MAIN_PAGE.split("<style>", 1)[1].split("</style>", 1)[0]
    settled = [p for p in picks if p["status"] == "settled"]
    wins = sum(1 for p in settled if p["payout"] == 1.0)
    losses = sum(1 for p in settled if p["payout"] == 0.0)
    pushes = len(settled) - wins - losses
    pnl = sum(p["pnl"] for p in settled)
    roi = pnl / (len(settled) * C.STAKE) if settled else None
    streak, kind = 0, None
    for p in sorted(settled, key=lambda p: p["settled_at"] or 0, reverse=True):
        r = "W" if p["payout"] == 1.0 else "L" if p["payout"] == 0.0 else None
        if r is None:
            continue
        if kind in (None, r):
            kind, streak = r, streak + 1
        else:
            break
    fmt_t = lambda t: datetime.fromtimestamp(t, TZ).strftime("%-I:%M %p")
    fmt_d = lambda t: datetime.fromtimestamp(t, TZ).strftime("%b %-d")
    tile = lambda lab, val, sub, cls="": (f"<div class='tile'><div class='muted'>{lab}</div>"
                                          f"<div class='val {cls}'>{val}</div><div class='muted'>{sub}</div></div>")
    H = [f"<header><div><h1>📈 Top 50 Consensus</h1><div class='muted'>"
         f"{datetime.fromtimestamp(now, TZ):%A, %B %-d · updated %-I:%M %p} ET · paper money only, no real bets"
         f"</div></div></header>"]
    rec = f"{wins}–{losses}" + (f"–{pushes}" if pushes else "")
    H.append("<section class='tiles'>"
             + tile("Record", rec, "wins – losses, all sports")
             + tile("Paper profit", money(pnl), f"${C.STAKE:.0f} per pick · {len(settled)} settled",
                    "pos" if pnl > 0 else "neg" if pnl < 0 else "")
             + tile("Return", f"{100*roi:+.1f}%" if roi is not None else "—", "profit ÷ money bet")
             + tile("Streak", f"{'🔥' if kind == 'W' else '🧊'} {streak} {kind}" if kind else "—", "current run")
             + "</section>")
    today = [p for p in picks if p["status"] == "open"]
    H.append("<section><h2>Open picks</h2>")
    if today:
        H.append("<div class='cards'>")
        for p in sorted(today, key=lambda p: p["game_start"]):
            win = bet_pnl(p["entry_price"], 1.0, p["fee_rate"] or 0, C.STAKE)
            H.append(f"<div class='card'><div class='card-top'><span><span class='tag t-{p['mtype']}'>"
                     f"{GAME_TYPES[p['mtype']]}</span> {esc(sport_name(p['sport']))} · {esc(p['game'])}</span>"
                     f"<span class='chip c-live'>{fmt_d(p['game_start'])} {fmt_t(p['game_start'])}</span></div>"
                     f"<div class='take'>TAKE <b>{esc(p['label'])}</b></div>"
                     f"<div class='price'>at {100*p['entry_price']:.0f}¢ · $100 wins {money(win)}</div>"
                     f"<div class='sharps'><b>{p['agree']}</b> of the top 50 on it, <b>{p['oppose']}</b> against"
                     f" (now {p['agree_now']}–{p['oppose_now']})</div></div>")
        H.append("</div>")
    else:
        H.append(f"<div class='empty'><div class='big'>No open picks</div><div class='muted'>A pick appears when "
                 f"{AGREE}+ of the top {N_TOP} hold the same side of a game starting in the next {LOOKAHEAD_H} hours, "
                 f"and more of them are on that side than the other.</div></div>")
    H.append("</section>")
    close = sorted((g for g in games.values() if not g["fires"] and g["agree"] >= 3),
                   key=lambda g: (-g["agree"], g["oppose"], g["start"]))[:12]
    H.append("<section><h2>🔥 Heating up <span class='muted'>(not picks yet)</span></h2>")
    if close:
        H.append("<table><tr><th>Start</th><th>Game</th><th>Side</th><th>On it · against</th></tr>")
        for g in close:
            H.append(f"<tr><td>{fmt_t(g['start'])}</td><td><span class='tag t-{g['mtype']}'>{GAME_TYPES[g['mtype']]}"
                     f"</span> {esc(g['game'])} <span class='muted'>{esc(sport_name(g['sport']))}</span></td>"
                     f"<td>{esc(g['labels'][g['side']])}</td><td><b>{g['agree']}</b> · {g['oppose']} "
                     f"<span class='muted'>({AGREE - g['agree']} more needed)</span></td></tr>")
        H.append("</table>")
    else:
        H.append("<p class='muted'>No upcoming game has 3+ of the list on one side yet.</p>" if games or now else "")
    H.append("</section>")
    done = sorted(settled + [p for p in picks if p["status"].startswith("skipped")],
                  key=lambda p: p["t_detected"], reverse=True)[:30]
    if done:
        H.append("<section><h2>Recent results</h2><table><tr><th>Day</th><th>Bet</th><th>Price</th><th>Result</th></tr>")
        for p in done:
            if p["status"] == "settled":
                res = ("<span class='chip c-win'>✅ WON " if p["payout"] == 1.0 else
                       "<span class='chip c-loss'>❌ LOST " if p["payout"] == 0.0 else
                       "<span class='chip c-dim'>↩️ PUSH ") + money(p["pnl"]) + "</span>"
            else:
                res = "<span class='chip c-dim'>skipped: no seller</span>"
            price = f"{100*p['entry_price']:.0f}¢" if p["entry_price"] is not None else "—"
            H.append(f"<tr><td>{fmt_d(p['game_start'])}</td><td><span class='tag t-{p['mtype']}'>"
                     f"{GAME_TYPES[p['mtype']]}</span> {esc(p['label'])} <span class='muted'>· {esc(p['game'])} · "
                     f"{p['agree']}–{p['oppose']}</span></td><td>{price}</td><td>{res}</td></tr>")
        H.append("</table></section>")
    ws = L["wallets"]
    H.append(f"<section><h2>The list <span class='muted'>(built {fmt_d(L['built_at'])} {fmt_t(L['built_at'])} ET)"
             f"</span></h2><details><summary>Top {len(ws)} by 30-day return, from {L['qualified']:,} qualifying bettors with "
             f"${L['min_volume_usd']:,}+ in sports bets</summary><table><tr><th>#</th><th>Bettor</th>"
             f"<th>30-day return</th><th>Profit</th><th>Bet volume</th></tr>")
    for i, w in enumerate(ws, 1):
        nm = w["name"] if w["name"] and not w["name"].startswith("0x") else w["wallet"][:10] + "…"
        H.append(f"<tr><td>{i}</td><td><a href='https://polymarket.com/profile/{esc(w['wallet'])}'>{esc(nm[:24])}"
                 f"</a></td><td>{100*w['roi']:+.0f}%</td><td>${w['pnl']:,.0f}</td><td>${w['volume_usd']:,.0f}</td></tr>")
    H.append("</table></details></section>")
    H.append(f"""<section class='rules'><h2>The rules</h2><ul>
<li><b>The list:</b> the {N_TOP} sports bettors with the best return over the last {WINDOW_DAYS} days (profit ÷ money
bet), among those who bet at least ${MIN_VOLUME_USD:,} on sports in that time. Rebuilt daily from Polymarket's
sports leaderboard.</li>
<li><b>A pick:</b> {AGREE}+ of the list hold the same side of a game, more than hold the other side. Any sport;
game winner, spread or over/under. A bettor counts if the bet is at least half their usual size.</li>
<li><b>Timing:</b> checked hourly for games starting in the next {LOOKAHEAD_H} hours. A pick locks the first time
the rule holds, at the best price on offer then. One pick per game per bet type.</li>
</ul><p class='muted'>Separate from the Sharp Consensus page. Not backtested: live paper results only, so expect
big swings until there are 100+ picks. Polymarket's 30-day profit counts open bets at today's price, so the list
can change day to day. Times are Eastern.</p></section>""")
    doc = (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
           f"content='width=device-width, initial-scale=1'><title>Top 50 Consensus picks</title>"
           f"<meta name='claude:search' content='Paper-tracked sports picks that fire when 10 of the 50 highest-return "
           f"Polymarket sports bettors of the last 30 days agree on a side. All sports. Record, profit, open picks, "
           f"heating-up games and the current top-50 list.'><style>{css}</style></head><body><div class='viz-root'>"
           + "\n".join(H) + "</div></body></html>\n")
    PAGE_FILE.parent.mkdir(exist_ok=True)
    PAGE_FILE.write_text(doc)
    return PAGE_FILE


# ------------------------------------------------------------------ commands

def run(log=True):
    now = int(time.time())
    L = load_list(now)
    games = scan(L, now)
    picks = load_picks()
    new = log_new(picks, games, L, now) if log else []
    settled = settle(picks, now) if log else []
    if log:
        save_picks(picks)
    out = page(picks, L, games, now)
    return games, new, settled, out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["list", "run", "today", "page"])
    a = ap.parse_args(argv)
    if a.cmd == "list":
        build_list()
        return
    if a.cmd == "page":
        now = int(time.time())
        print(page(load_picks(), load_list(now, refresh=False), {}, now))
        return
    games, new, settled, out = run(log=a.cmd == "run")
    for p in new:
        tag = "*** NEW PICK" if p["status"] == "open" else "signal, skipped (no seller)"
        price = f"{100*p['entry_price']:.0f}¢" if p["entry_price"] is not None else "-"
        print(f"{tag}: {GAME_TYPES[p['mtype']]} {p['label']} ({p['game']}, "
              f"{datetime.fromtimestamp(p['game_start'], TZ):%-I:%M %p} ET) @ {price} "
              f"[{p['agree']} agree, {p['oppose']} against]")
    for p in settled:
        print(f"RESULT: {p['label']} {'WON' if p['payout'] == 1 else 'LOST' if p['payout'] == 0 else 'PUSH'} "
              f"{money(p['pnl'])}")
    top = sorted(games.values(), key=lambda g: (-g["agree"], g["oppose"]))[:8]
    print(f"{len(games)} upcoming game markets held by the list. Most agreement:")
    for g in top:
        print(f"  {datetime.fromtimestamp(g['start'], TZ):%a %-I:%M %p} {g['sport'][:10]:10} "
              f"{GAME_TYPES[g['mtype']]:11} {g['labels'][g['side']][:40]:40} {g['agree']:>2} on, {g['oppose']} against"
              f"{'  PICK' if g['fires'] else ''}")
    print("page:", out)


if __name__ == "__main__":
    sys.exit(main())
