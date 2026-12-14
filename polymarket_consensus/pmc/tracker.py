"""Paper tracker (read-only; never places orders, never uses keys).

  python -m pmc.tracker approve [--type spreads]   # freeze a backtested rule -> tracker_state/approved_<type>.json
  python -m pmc.tracker snapshot                   # (monthly, needs the full database) refresh the expert lists
  python -m pmc.tracker run                        # hourly or more often: flag picks, settle, rebuild the picks page
  python -m pmc.tracker today                      # same view, prints it, logs nothing
  python -m pmc.tracker summary                    # weekly live-vs-backtest summary -> reports/paper_summary.md
  python -m pmc.tracker dashboard                  # rebuild the picks page from saved picks (no API calls)

Everything `run` needs lives in tracker_state/ (committed to git): the approved rules, the expert lists for the
current month (snapshot) and every paper pick (paper_picks.csv). So `run` also works on a fresh cloud machine
without the 21 GB database: it only pulls today's games. Only games that start TODAY (config.TRACK_TZ, Eastern)
are considered. One pick per game per bet type.
"""
import argparse
import csv
import json
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import api
from . import config as C
from . import dashboard
from .backtest import paths, rank_source
from .core import bet_pnl, counts_at, first_fire, market_fee_rate, side0_delta, sweep_market
from .db import connect
from .fetch import pull_markets_trades, scan_events
from .lines import LINE_TYPES, build_line_liquidity, gate_series
from .timeutil import add_months, iso, month_label, month_start

STATE = C.ROOT / "tracker_state"
PICKS_CSV = STATE / "paper_picks.csv"
SNAPSHOT = STATE / "experts.json"
TYPE_NAME = {"moneyline": "Game winner", "spreads": "Spread", "totals": "Over/Under"}
# Live database: a scratch cache of today's games. Never the research database (keeps live pulls of unfinished
# games out of the backtest data). PMC_DB overrides it.
LIVE_DB = C.DATA_DIR / "live.sqlite"

PICK_COLS = [("condition_id", "TEXT PRIMARY KEY"), ("mtype", "TEXT"), ("event_id", "TEXT"), ("league", "TEXT"),
             ("game", "TEXT"), ("label", "TEXT"), ("other_label", "TEXT"), ("side", "INTEGER"),
             ("game_start", "INTEGER"), ("t_signal", "INTEGER"), ("t_detected", "INTEGER"), ("t_entry", "INTEGER"),
             ("entry_price", "REAL"), ("price_source", "TEXT"), ("fee_rate", "REAL"), ("agree", "INTEGER"),
             ("oppose", "INTEGER"), ("experts_agree", "TEXT"), ("experts_oppose", "TEXT"), ("status", "TEXT"),
             ("payout", "REAL"), ("pnl", "REAL"), ("settled_at", "INTEGER"), ("agree_now", "INTEGER"),
             ("oppose_now", "INTEGER"), ("now_at", "INTEGER"), ("experts_month", "INTEGER")]
NUM = {c: t for c, t in PICK_COLS if t in ("INTEGER", "REAL")}


# ------------------------------------------------------------------ state files


def approved_file(mt):
    return STATE / f"approved_{mt}.json"


def load_approved():
    return {mt: json.load(open(approved_file(mt))) for mt in C.MARKET_TYPES if approved_file(mt).exists()}


def ensure_picks_table(con):
    con.execute("CREATE TABLE IF NOT EXISTS paper_picks (" + ", ".join(f"{c} {t}" for c, t in PICK_COLS) + ")")


def load_picks(con):
    """paper_picks.csv is the source of truth; the SQLite table is rebuilt from it every run."""
    con.execute("DROP TABLE IF EXISTS paper_picks")
    ensure_picks_table(con)
    if PICKS_CSV.exists():
        with open(PICKS_CSV, newline="") as fh:
            for r in csv.DictReader(fh):
                vals = []
                for c, _ in PICK_COLS:
                    v = r.get(c, "")
                    if v == "" or c not in NUM:
                        vals.append(None if v == "" else v)
                    else:
                        vals.append(float(v) if NUM[c] == "REAL" else int(float(v)))
                con.execute(f"INSERT INTO paper_picks VALUES ({','.join('?' * len(PICK_COLS))})", vals)
    con.commit()


def save_picks(con):
    STATE.mkdir(exist_ok=True)
    cur = con.execute(f"SELECT {', '.join(c for c, _ in PICK_COLS)} FROM paper_picks ORDER BY game_start, condition_id")
    tmp = PICKS_CSV.with_suffix(".tmp")
    with open(tmp, "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow([c for c, _ in PICK_COLS])
        wr.writerows(cur.fetchall())
    os.replace(tmp, PICKS_CSV)


def load_snapshot(now):
    """Expert lists by month. If this month's list hasn't been built yet, the newest one is used and
    flagged (returned as `stale`) so the page can say so."""
    if not SNAPSHOT.exists():
        raise SystemExit("No expert snapshot: run `python -m pmc.tracker snapshot` on the machine with the database.")
    months = {int(k): v for k, v in json.load(open(SNAPSHOT))["months"].items()}
    cur, stale = month_start(now), None
    if cur not in months:
        stale = max(months)
        months[cur] = months[stale]
    return months, stale


# ------------------------------------------------------------------ approve / snapshot


def cmd_approve(a):
    P = paths(a.type)
    ch = json.load(open(P["choice"]))
    hold = json.load(open(P["holdout"])) if P["holdout"].exists() else None
    out = dict(mtype=a.type, key=ch["chosen"]["key"], params=ch["chosen"]["params"], lookbacks=ch.get("lookbacks"),
               approved_at=int(time.time()), expect=hold["final"]["holdout"] if hold else None, verdict=a.verdict)
    STATE.mkdir(exist_ok=True)
    json.dump(out, open(approved_file(a.type), "w"), indent=1)
    print("approved", a.type, out["params"])


def stale_markets(con):
    """Closed markets whose trades were downloaded before they closed (so later trades are missing)."""
    return con.execute("""SELECT DISTINCT m.condition_id, m.token0, m.token1 FROM markets m JOIN pull_state p
        ON p.condition_id = m.condition_id WHERE m.closed = 1 AND m.closed_time IS NOT NULL
        AND p.pulled_at < m.closed_time""").fetchall()


def cmd_snapshot(a):
    """Write this month's and last month's expert lists for every approved rule to tracker_state/experts.json.
    Needs the full database; first rebuilds the monthly rankings if this month is missing (same rolling rule)."""
    from .experts import build_pools, build_wallet_market, months_between
    con = connect()
    now = int(time.time())
    m = month_start(now)
    appr = load_approved()
    have = con.execute("SELECT 1 FROM sqlite_master WHERE name='pools'").fetchone() and \
        con.execute("SELECT 1 FROM pools WHERE month=? LIMIT 1", (m,)).fetchone()
    if not have or a.rebuild:
        print("rebuilding expert rankings (same rolling rule) ...", flush=True)
        for lg in C.LEAGUES:                       # newly finished games of every type -> their trades
            scan_events(con, lg, iso(now - 40 * 86400), iso(now), closed="true")
        todo = [r[:3] for r in con.execute("""SELECT condition_id, token0, token1, market_type, volume FROM markets
            WHERE closed=1 AND payout0 IS NOT NULL AND closed_time >= ?""", (now - 40 * 86400,))
                if (r[4] or 0) >= C.MIN_LINE_VOLUME.get(r[3], 0)]
        pull_markets_trades(con, todo)
        stale = stale_markets(con)
        if stale:                       # downloaded while still open: trades are incomplete, fetch them again
            print(f"re-pulling {len(stale)} markets downloaded before they closed", flush=True)
            pull_markets_trades(con, stale, force=True)
        build_wallet_market(con)
        lo_ts = con.execute("SELECT MIN(game_start) FROM markets WHERE payout0 IS NOT NULL").fetchone()[0]
        lbs = sorted(set(C.LOOKBACK_MONTHS) | {v["key"][0] for v in appr.values()})
        build_pools(con, months_between(lo_ts, add_months(m, 1)), lbs, list(C.LEAGUES))
    has_mt = "mtype" in {r[1] for r in con.execute("PRAGMA table_info(pools)")}
    mt_sql = "mtype=? AND" if has_mt else "? IS NOT NULL AND"     # tables built before bet types = game winner only
    months = {}
    for mo in (add_months(m, -1), m):
        months[mo] = {}
        for mt, ap in appr.items():
            X, score, scope, N = ap["key"][:4]
            src, sc0 = rank_source(score, mt)
            scopes = ["all"] if scope == "all" else list(C.LEAGUES)
            if not has_mt and src != "moneyline":
                raise SystemExit("Rankings predate bet types: run `python -m pmc.experts build` first.")
            pool = {sc: [w for (w,) in con.execute(f"""SELECT wallet FROM pools WHERE {mt_sql} month=? AND lookback=?
                    AND score=? AND scope=? AND rank<=? ORDER BY rank""", (src, mo, X, sc0, sc, N))] for sc in scopes}
            wallets = set().union(*pool.values())
            med = {w: mb for w, mb in con.execute(f"""SELECT wallet, median_bet FROM median_bets WHERE {mt_sql} month=?
                   AND lookback=?""", (src, mo, X)) if w in wallets}
            months[mo][mt] = dict(pool=pool, med=med)
            print(f"{month_label(mo)} {mt}: {len(wallets)} experts")
    STATE.mkdir(exist_ok=True)
    json.dump(dict(built_at=now, months={str(k): v for k, v in months.items()}), open(SNAPSHOT, "w"))
    print(SNAPSHOT)


# ------------------------------------------------------------------ live evaluation


def end_of_today(now):
    """Epoch of the next local midnight in config.TRACK_TZ (Eastern): 'today' ends there."""
    local = datetime.fromtimestamp(now, ZoneInfo(C.TRACK_TZ))
    return int((local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def best_ask(token_id):
    """Current lowest ask from the public order book (read-only GET)."""
    try:
        b = api.get(f"{C.CLOB}/book", {"token_id": token_id})
    except Exception:
        return None
    asks = [float(a["price"]) for a in b.get("asks") or []]
    return min(asks) if asks else None


def refresh(con, now, types):
    """Scan today's games (plus recently finished ones, to settle picks) and pull today's trades."""
    open_starts = [r[0] for r in con.execute("SELECT game_start FROM paper_picks WHERE status='open'")]
    lo_closed = min([now - 3 * 86400] + [s - 86400 for s in open_starts])
    hi = iso(end_of_today(now) + 86400)
    for lg in C.LEAGUES:
        scan_events(con, lg, iso(lo_closed), hi, closed="true", min_volume=False)
        scan_events(con, lg, iso(now - 86400), hi, closed="false")
    q = f"""SELECT condition_id, token0, token1, market_type, volume FROM markets WHERE closed=0
        AND game_start > ? AND game_start < ? AND market_type IN ({','.join('?' * len(types))}) ORDER BY game_start"""
    # Lines need LINE_MIN_PRESTART_USD of aggressor trading; Gamma's volume is always at least that much, so lines
    # below it in Gamma volume can't qualify yet (saves API calls). The aggressor feed then decides exactly.
    rows = [r for r in con.execute(q, (now, end_of_today(now), *types))
            if r[3] == "moneyline" or (r[4] or 0) >= C.LINE_MIN_PRESTART_USD]
    pull_markets_trades(con, [r[:3] for r in rows], force=True, quiet=True, kinds=("all",))
    lines = [r[:3] for r in rows if r[3] in LINE_TYPES]
    if lines:
        pull_markets_trades(con, lines, force=True, quiet=True, kinds=("taker",))
        build_line_liquidity(con, [r[0] for r in lines], now=now)
    return [r[:4] for r in rows]


def labels(mt, question, outcomes, raw):
    """Plain-English names of the two sides ("Knicks −4.5" / "Hornets +4.5", "Over 208.5") and of the game.
    Spread sign comes from the question ("Spread: Knicks (-4.5)", always about the first outcome): Gamma's `line`
    field has the wrong sign on some older markets."""
    names = json.loads(outcomes or '["side 0","side 1"]')
    try:
        line = float(json.loads(raw or "{}").get("line"))
    except (TypeError, ValueError):
        line = None
    q = question or ""
    m = re.search(r"\(([+\-−]?\d+(?:\.\d+)?)\)\s*$", q)
    if mt == "spreads" and m:
        line = float(m.group(1).replace("−", "-"))
    if mt == "spreads" and line is not None:
        fmt = lambda v: f"{v:+g}".replace("-", "−")
        return [f"{names[0]} {fmt(line)}", f"{names[1]} {fmt(-line)}"], f"{names[0]} vs {names[1]}"
    if mt == "totals" and line is not None:
        return [f"{names[0]} {line:g}", f"{names[1]} {line:g}"], q.split(":")[0].replace(" vs. ", " vs ")
    return [names[0], names[1]], q.replace(" vs. ", " vs ")


def evaluate(con, cid, key, now, snap, mt):
    """Apply an approved rule to one market using only trades visible at `now`."""
    X, score, scope, N, y, w, k, mm, dmin, band = key
    row = con.execute("""SELECT league, game_start, question, outcomes, fees_enabled, fee_rate, event_id, raw
        FROM markets WHERE condition_id=?""", (cid,)).fetchone()
    lg, start = row[0], row[1]
    t_liq = None
    if mt in LINE_TYPES:            # a line only counts once it is liquid (same rule as the backtest)
        liq = con.execute("SELECT t_liq, ok FROM line_liquidity WHERE condition_id=?", (cid,)).fetchone()
        if not liq or not liq[1]:
            return None
        t_liq = liq[0]
    sc = "all" if scope == "all" else lg
    months = sorted(snap)[-2:]
    pools = {mo: set(snap[mo].get(mt, {}).get("pool", {}).get(sc, [])) for mo in months}
    med = {mo: snap[mo].get(mt, {}).get("med", {}) for mo in months}
    pool = set().union(*pools.values())
    evs = []
    for ts, wal, oi, sd, p, sz in con.execute("""SELECT ts, wallet, outcome_index, side, price, size FROM trades
            WHERE condition_id=? AND ts<=? ORDER BY ts""", (cid, now)):
        if wal in pool:
            d, p0 = side0_delta(oi, sd, p, sz)
            evs.append((ts, wal, d, p0))
    series = sweep_market(evs, start, pools, med, (y,), boundaries=[months[-1]])[y] if evs else []
    series = gate_series(series, t_liq)
    quals = series[-1][1] if series else []
    w_sec = None if w is None else w * 3600
    labs, game = labels(mt, row[2], row[3], row[7])
    return dict(cid=cid, mt=mt, league=lg, start=start, event=row[6], fees=(row[4], row[5]), labels=labs, game=game,
                quals=quals, counts=counts_at(quals, start, w_sec),
                fire=first_fire(series, start, w_sec, k, mm) if series else None)


def per_game(evals):
    """One board entry per (game, bet type): the line that fired first, else the line with most agreement."""
    best = {}
    for ev in evals:
        a0, a1, n0, n1 = ev["counts"]
        f = ev["fire"]
        rank = (0, f[0]) if f else (1, -max(a0, a1), n1 if a0 >= a1 else n0)
        key = (ev["event"], ev["mt"])
        if key not in best or rank < best[key][0]:
            best[key] = (rank, ev)
    return [v[1] for v in best.values()]


def write_board(con, board, now):
    con.execute("DROP TABLE IF EXISTS board")
    con.execute(dashboard.BOARD_SQL)
    for ev in board:
        a0, a1, n0, n1 = ev["counts"]
        f = ev["fire"]
        con.execute(f"INSERT INTO board VALUES ({','.join('?' * 15)})",
                    (ev["cid"], ev["mt"], ev["event"], ev["league"], ev["game"], ev["labels"][0], ev["labels"][1],
                     ev["start"], a0, a1, n0, n1, f[1] if f else None, f[0] if f else None, now))
    con.commit()


def pick_record(ev, now, price, src, status, stale):
    t_sig, side, ag, op = ev["fire"]
    a0, a1, n0, n1 = ev["counts"]
    q = ev["quals"]
    return dict(condition_id=ev["cid"], mtype=ev["mt"], event_id=ev["event"], league=ev["league"], game=ev["game"],
                label=ev["labels"][side], other_label=ev["labels"][1 - side], side=side, game_start=ev["start"],
                t_signal=t_sig, t_detected=now, t_entry=now if price is not None else None, entry_price=price,
                price_source=src,
                fee_rate=market_fee_rate(ev["fees"][0], ev["fees"][1], now, ev["league"], C.FEE_SCHEDULE),
                agree=ag, oppose=op, experts_agree=json.dumps([x[0] for x in q if x[1] == side]),
                experts_oppose=json.dumps([x[0] for x in q if x[1] != side]), status=status,
                agree_now=a1 if side else a0, oppose_now=n0 if side else n1, now_at=now,
                experts_month=stale or month_start(now))


def run(log_picks=True):
    appr = load_approved()
    if not appr:
        raise SystemExit("No approved rule. Review the report, then: python -m pmc.tracker approve")
    con = connect(None if os.environ.get("PMC_DB") else LIVE_DB)
    load_picks(con)
    now = int(time.time())
    snap, stale = load_snapshot(now)
    games = refresh(con, now, list(appr))
    evals = [e for e in (evaluate(con, cid, appr[mt]["key"], now, snap, mt) for cid, _, _, mt in games) if e]
    tok = {cid: (t0, t1) for cid, t0, t1, _ in games}
    board = per_game(evals)
    write_board(con, board, now)
    # A game is locked for a bet type once it has a real (open or settled) pick. A line that fired but was skipped
    # (price out of range, no seller) is logged once and never re-checked, but other lines of that game still can
    # be picked - the same as the backtest, which takes the first line whose entry price passes.
    picked = set(con.execute("SELECT event_id, mtype FROM paper_picks WHERE status IN ('open', 'settled')").fetchall())
    logged = {r[0] for r in con.execute("SELECT condition_id FROM paper_picks")}
    for ev in evals:     # keep "top bettors now" current on lines we already picked (display only)
        r = con.execute("SELECT side FROM paper_picks WHERE condition_id=?", (ev["cid"],)).fetchone()
        if r:
            a0, a1, n0, n1 = ev["counts"]
            con.execute("UPDATE paper_picks SET agree_now=?, oppose_now=?, now_at=? WHERE condition_id=?",
                        (a1 if r[0] else a0, n0 if r[0] else n1, now, ev["cid"]))
    fired = {}
    for ev in evals:     # every new line that fired, grouped per (game, bet type), earliest signal first
        if ev["fire"] and ev["cid"] not in logged:
            fired.setdefault((ev["event"], ev["mt"]), []).append(ev)
    new = []
    for gk, cands in fired.items():
        if not log_picks or gk in picked:
            continue
        X, score, scope, N, y, w, k, mm, dmin, band = appr[gk[1]]["key"]
        cands.sort(key=lambda e: e["fire"][0])
        for ev in cands:                 # like the backtest: first line (signal order) buyable inside the price range
            if now < ev["fire"][0] + dmin * 60:
                break                    # the rule's waiting time isn't over yet: next run
            price, src = None, None
            if now >= ev["start"]:
                status = "skipped_started"
            else:
                price, src = best_ask(tok[ev["cid"]][ev["fire"][1]]), "clob_best_ask"
                status = ("skipped_no_price" if price is None else
                          "skipped_price_band" if band and not (band[0] <= price <= band[1]) else "open")
            rec = pick_record(ev, now, price, src, status, stale)
            con.execute(f"INSERT INTO paper_picks ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})",
                        list(rec.values()))
            new.append(rec)
            if status == "open":
                picked.add(gk)
                break
    for cid, side, price, fee in con.execute("""SELECT condition_id, side, entry_price, fee_rate FROM paper_picks
            WHERE status='open'""").fetchall():
        r = con.execute("SELECT payout0, payout1 FROM markets WHERE condition_id=?", (cid,)).fetchone()
        if r and r[0] is not None:
            payout = r[0] if side == 0 else r[1]
            con.execute("UPDATE paper_picks SET status='settled', payout=?, pnl=?, settled_at=? WHERE condition_id=?",
                        (payout, bet_pnl(price, payout, fee, C.STAKE), now, cid))
    con.commit()
    if log_picks:
        save_picks(con)
    page = dashboard.build(con, appr, now, stale)
    return board, new, page, stale


def cmd_run(a):
    board, new, page, stale = run(log_picks=True)
    for r in new:
        tag = "*** NEW PICK" if r["status"] == "open" else "signal, skipped"
        print(f"{tag}: {TYPE_NAME[r['mtype']]} {r['label']} ({r['game']}) @ {r['entry_price']} "
              f"[{r['agree']} agree, {r['oppose']} oppose] {r['status']}")
    if stale:
        print(f"WARNING: expert lists are from {month_label(stale)}; run `tracker snapshot` with the database.")
    print(f"run done {iso(int(time.time()))}: {len(board)} game/bet-type boards, {len(new)} new picks; page {page}")


def cmd_today(a):
    board, _, page, _ = run(log_picks=False)
    tz = ZoneInfo(C.TRACK_TZ)
    for ev in sorted(board, key=lambda e: (e["start"], e["game"], e["mt"])):
        a0, a1, n0, n1 = ev["counts"]
        sig = f"PICK {ev['labels'][ev['fire'][1]]}" if ev["fire"] else ""
        print(f"{datetime.fromtimestamp(ev['start'], tz):%-I:%M %p} {ev['league'].upper():4} "
              f"{TYPE_NAME[ev['mt']]:11} {ev['labels'][0][:22]:22} {a0:>2} vs {a1:<2} {ev['labels'][1][:22]:22} {sig}")
    print("page:", page)


def cmd_dashboard(a):
    con = connect(os.environ.get("PMC_DB") or ":memory:")
    load_picks(con)
    now = int(time.time())
    stale = load_snapshot(now)[1] if SNAPSHOT.exists() else None
    print(dashboard.build(con, load_approved(), now, stale))


def cmd_summary(a):
    con = connect(":memory:")
    load_picks(con)
    L = ["# Paper tracking: weekly summary", "", f"Generated {iso(int(time.time()))}", ""]
    for mt, ap in load_approved().items():
        L += [f"## {TYPE_NAME[mt]}", ""]
        h = ap.get("expect")
        if h:
            L += [f"Backtest expectation (final test): ROI {100*h.get('roi', 0):.1f}% (95% range "
                  f"{100*h['ci'][0]:.1f}% to {100*h['ci'][1]:.1f}%), win rate {100*h.get('win_rate', 0):.1f}%.", ""]
        rows = con.execute("""SELECT strftime('%Y-W%W', t_entry, 'unixepoch'), COUNT(*), AVG(payout), AVG(entry_price),
            SUM(pnl) FROM paper_picks WHERE status='settled' AND mtype=? GROUP BY 1 ORDER BY 1""", (mt,)).fetchall()
        L += ["| Week | Picks | Win rate | Avg price | P&L | ROI |", "|---|---|---|---|---|---|"]
        tn = tp = 0
        for wk, n, wr, avp, pnl in rows:
            tn += n
            tp += pnl
            L.append(f"| {wk} | {n} | {100*wr:.0f}% | {avp:.2f} | ${pnl:,.0f} | {100*pnl/(n*C.STAKE):.1f}% |")
        if tn:
            L += ["", f"**Total:** {tn} settled picks, P&L ${tp:,.0f}, ROI {100*tp/(tn*C.STAKE):.1f}%."]
            if h:
                live = tp / (tn * C.STAKE)
                L.append(f"Live ROI is **{'inside' if h['ci'][0] <= live <= h['ci'][1] else 'outside'}** the "
                         f"backtest's 95% range. Under ~100 picks, expect big swings either way.")
        sk = con.execute("""SELECT status, COUNT(*) FROM paper_picks WHERE mtype=? AND status LIKE 'skipped%'
            GROUP BY 1""", (mt,)).fetchall()
        if sk:
            L += ["", "Signals that fired but could not be entered: " + ", ".join(f"{s}: {n}" for s, n in sk)]
        L.append("")
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / "paper_summary.md"
    out.write_text("\n".join(L) + "\n")
    print(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["approve", "snapshot", "run", "today", "summary", "dashboard"])
    ap.add_argument("--type", default="moneyline", choices=list(C.MARKET_TYPES), help="approve: which bet type")
    ap.add_argument("--verdict", default=None, help="approve: one-line backtest verdict shown on the page")
    ap.add_argument("--rebuild", action="store_true", help="snapshot: rebuild rankings even if this month exists")
    a = ap.parse_args(argv)
    {"approve": cmd_approve, "snapshot": cmd_snapshot, "run": cmd_run, "today": cmd_today, "summary": cmd_summary,
     "dashboard": cmd_dashboard}[a.cmd](a)


if __name__ == "__main__":
    main()
