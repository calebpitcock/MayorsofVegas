"""Paper tracker (read-only; never places orders, never uses keys).

  python -m pmc.tracker approve          # freeze the final combo you approved -> data/approved_combo.json
  python -m pmc.tracker run              # run on a schedule (every few minutes on game days)
  python -m pmc.tracker today            # today's games: how many top bettors are on each side
  python -m pmc.tracker summary          # weekly live-vs-backtest summary -> reports/paper_summary.md
  python -m pmc.tracker dashboard        # rebuild reports/picks.html from saved data (no API calls)

Only games that start TODAY (in config.TRACK_TZ) are considered.
`run` does: refresh markets -> pull trades (new closed markets + today's games) ->
rebuild the expert pool with the same rolling rule if a new month started ->
flag picks on upcoming games -> settle resolved picks -> export CSV.
"""
import argparse
import csv
import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import api
from . import dashboard
from . import config as C
from .backtest import CHOICE_FILE, HOLDOUT_FILE
from .core import bet_pnl, counts_at, first_fire, market_fee_rate, side0_delta, sweep_market
from .db import connect
from .experts import build_pools, build_wallet_market, months_between
from .fetch import pull_markets_trades, scan_events
from .timeutil import add_months, iso, month_start

APPROVED = C.DATA_DIR / "approved_combo.json"
CSV_OUT = C.DATA_DIR / "paper_picks.csv"

PICKS_SQL = """CREATE TABLE IF NOT EXISTS paper_picks (
    condition_id TEXT PRIMARY KEY, league TEXT, question TEXT, outcome TEXT, side INTEGER,
    game_start INTEGER, t_signal INTEGER, t_detected INTEGER, t_entry INTEGER,
    entry_price REAL, price_source TEXT, fee_rate REAL, agree INTEGER, oppose INTEGER,
    experts_agree TEXT, experts_oppose TEXT, status TEXT, payout REAL, pnl REAL, settled_at INTEGER)"""
# Counts on the picked side / other side as of the latest run before the game (display + later analysis only;
# a pick, once logged, is never cancelled: that is how the backtest scored it).
LATER_COLS = (("agree_now", "INTEGER"), ("oppose_now", "INTEGER"), ("now_at", "INTEGER"))


def ensure_picks_table(con):
    con.execute(PICKS_SQL)
    have = {r[1] for r in con.execute("PRAGMA table_info(paper_picks)")}
    for c, t in LATER_COLS:
        if c not in have:
            con.execute(f"ALTER TABLE paper_picks ADD COLUMN {c} {t}")


def best_ask(token_id):
    """Current lowest ask from the public order book (read-only GET)."""
    try:
        b = api.get(f"{C.CLOB}/book", {"token_id": token_id})
    except Exception:
        return None
    asks = [float(a["price"]) for a in b.get("asks") or []]
    return min(asks) if asks else None


def cmd_approve(a):
    ch = json.load(open(CHOICE_FILE))
    out = dict(key=ch["chosen"]["key"], params=ch["chosen"]["params"], lookbacks=ch.get("lookbacks"),
               approved_at=int(time.time()))
    json.dump(out, open(APPROVED, "w"), indent=1)
    print("approved:", out["params"])


def end_of_today(now):
    """Epoch of the next local midnight in config.TRACK_TZ: 'today' ends there."""
    tz = ZoneInfo(C.TRACK_TZ)
    local = datetime.fromtimestamp(now, tz)
    nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(nxt.timestamp())


def refresh(con, now):
    lo = datetime.fromtimestamp(now - 40 * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hi = datetime.fromtimestamp(end_of_today(now) + 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mid = datetime.fromtimestamp(now - 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for lg in C.LEAGUES:
        scan_events(con, lg, lo, hi, closed="true")
        scan_events(con, lg, mid, hi, closed="false")
    closed = con.execute("""SELECT condition_id, token0, token1 FROM markets WHERE closed=1 AND payout0 IS NOT NULL
        AND closed_time >= ?""", (now - 40 * 86400,)).fetchall()
    pull_markets_trades(con, closed, quiet=True)                    # cached once pulled
    # games we pulled while live are missing their in-game / final trades: re-pull them once after close
    stale = con.execute("""SELECT m.condition_id, m.token0, m.token1 FROM markets m JOIN pull_state p
        ON p.condition_id=m.condition_id AND p.kind='all'
        WHERE m.closed=1 AND m.payout0 IS NOT NULL AND p.pulled_at < m.closed_time""").fetchall()
    pull_markets_trades(con, stale, force=True, quiet=True)
    upcoming = con.execute("""SELECT condition_id, token0, token1 FROM markets WHERE closed=0
        AND game_start > ? AND game_start < ? ORDER BY game_start""", (now, end_of_today(now))).fetchall()
    pull_markets_trades(con, upcoming, force=True, quiet=True)      # today's games: re-pull every run
    return upcoming


def ensure_pools(con, now, lookback):
    m = month_start(now)
    have = con.execute("SELECT 1 FROM sqlite_master WHERE name='pools'").fetchone() and \
        con.execute("SELECT 1 FROM pools WHERE month=? AND lookback=? LIMIT 1", (m, lookback)).fetchone()
    if have:
        return
    print("new month: rebuilding expert pools with the same rolling rule ...", flush=True)
    build_wallet_market(con)
    lo = con.execute("SELECT MIN(game_start) FROM markets WHERE payout0 IS NOT NULL").fetchone()[0]
    build_pools(con, months_between(lo, add_months(m, 1)), sorted(set(C.LOOKBACK_MONTHS) | {lookback}),
                list(C.LEAGUES))


def evaluate(con, cid, key, now, months, med):
    """Apply the approved rule to one game using only trades visible at `now`."""
    X, score, scope, N, y, w, k, mm, dmin, band = key
    m = months[-1]
    row = con.execute("""SELECT league, game_start, question, outcomes, fees_enabled, fee_rate FROM markets
        WHERE condition_id=?""", (cid,)).fetchone()
    lg, start = row[0], row[1]
    sc = "all" if scope == "all" else lg
    pools = {mo: {w_ for (w_,) in con.execute("""SELECT wallet FROM pools WHERE month=? AND lookback=?
             AND score=? AND scope=? AND rank<=?""", (mo, X, score, sc, N))} for mo in months}
    pool = set().union(*pools.values())
    evs = []
    for ts, wal, oi, sd, p, sz in con.execute("""SELECT ts, wallet, outcome_index, side, price, size FROM trades
            WHERE condition_id=? AND ts<=? ORDER BY ts""", (cid, now)):
        if wal in pool:
            d, p0 = side0_delta(oi, sd, p, sz)
            evs.append((ts, wal, d, p0))
    series = sweep_market(evs, start, pools, med, (y,), boundaries=[m])[y] if evs else []
    quals = series[-1][1] if series else []
    w_sec = None if w is None else w * 3600
    return dict(market=row, quals=quals, counts=counts_at(quals, start, w_sec),
                fire=first_fire(series, start, w_sec, k, mm) if series else None)


def write_board(con, games, key, now, months, med):
    """Score every game left today and save it (table `board`) for the picks page. Returns {cid: eval}."""
    con.execute(dashboard.BOARD_SQL)
    con.execute("DELETE FROM board")
    evs = {}
    for cid, _, _ in games:
        ev = evaluate(con, cid, key, now, months, med)
        evs[cid] = ev
        lg, start, q, outs = ev["market"][:4]
        names = json.loads(outs or '["side 0","side 1"]')
        a0, a1, n0, n1 = ev["counts"]
        f = ev["fire"]
        con.execute("INSERT INTO board VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, lg, q, names[0], names[1], start, a0, a1, n0, n1,
                     f[1] if f else None, f[0] if f else None, now))
    con.commit()
    return evs


def expectation():
    return json.load(open(HOLDOUT_FILE))["final"]["holdout"] if HOLDOUT_FILE.exists() else None


def load_combo():
    if APPROVED.exists():
        return json.load(open(APPROVED)), True
    if CHOICE_FILE.exists():
        ch = json.load(open(CHOICE_FILE))
        return dict(key=ch["chosen"]["key"], params=ch["chosen"]["params"]), False
    raise SystemExit("No combo yet: run the backtest first.")


def cmd_today(a):
    """Today's games and how many top bettors are on each side right now (no picks are logged)."""
    combo, approved = load_combo()
    X, score, scope, N, y, w, k, mm, dmin, band = combo["key"]
    con = connect()
    now = int(time.time())
    games = refresh(con, now) if not a.no_refresh else con.execute(
        """SELECT condition_id, token0, token1 FROM markets WHERE closed=0 AND game_start > ? AND game_start < ?
           ORDER BY game_start""", (now, end_of_today(now))).fetchall()
    ensure_pools(con, now, X)
    m = month_start(now)
    months = (add_months(m, -1), m)
    med = {mo: dict(con.execute("SELECT wallet, median_bet FROM median_bets WHERE month=? AND lookback=?", (mo, X)))
           for mo in months}
    tz = ZoneInfo(C.TRACK_TZ)
    print(f"Today's games ({C.TRACK_TZ}); rule: >= {k} of top {N} agree, <= {mm} opposed"
          + ("" if approved else "  [rule not yet approved: showing the backtest's choice]"))
    rows = []
    evs = write_board(con, games, combo["key"], now, months, med)
    for cid, _, _ in games:
        ev = evs[cid]
        lg, start, q, outs = ev["market"][:4]
        names = json.loads(outs or '["side 0","side 1"]')
        a0, a1, n0, n1 = ev["counts"]
        f = ev["fire"]
        sig = f"PICK {names[f[1]]}" if f else ""
        when = datetime.fromtimestamp(start, tz).strftime("%H:%M")
        rows.append((when, lg.upper(), q, names[0], a0, names[1], a1, sig))
        print(f"{when} {lg.upper():4} {q[:44]:44} | {names[0][:18]:18} {a0:>2} vs {a1:<2} {names[1][:18]:18} {sig}")
    C.REPORT_DIR.mkdir(exist_ok=True)
    with open(C.REPORT_DIR / "today.csv", "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["start_local", "league", "game", "side_a", "experts_on_a", "side_b", "experts_on_b", "signal"])
        wr.writerows(rows)
    print("picks page:", dashboard.build(con, combo, now, expectation()))


def cmd_run(a):
    if not APPROVED.exists():
        raise SystemExit("No approved combo. Review the report, then run: python -m pmc.tracker approve")
    combo = json.load(open(APPROVED))
    X, score, scope, N, y, w, k, mm, dmin, band = combo["key"]
    con = connect()
    ensure_picks_table(con)
    now = int(time.time())
    upcoming = refresh(con, now)
    ensure_pools(con, now, X)
    m = month_start(now)
    months = (add_months(m, -1), m)          # a market's pre-game trading can span a month boundary
    med = {mo: dict(con.execute("SELECT wallet, median_bet FROM median_bets WHERE month=? AND lookback=?", (mo, X)))
           for mo in months}
    evs = write_board(con, upcoming, combo["key"], now, months, med)
    for cid, tok0, tok1 in upcoming:
        logged = con.execute("SELECT side FROM paper_picks WHERE condition_id=?", (cid,)).fetchone()
        if logged:
            a0, a1, n0, n1 = evs[cid]["counts"]
            s_ = logged[0]
            con.execute("UPDATE paper_picks SET agree_now=?, oppose_now=?, now_at=? WHERE condition_id=?",
                        (a1 if s_ else a0, n0 if s_ else n1, now, cid))
            continue
        ev = evs[cid]
        lg, start, q, outs, fen, frate = ev["market"]
        f = ev["fire"]
        if not f:
            continue
        t_sig, side, ag, op = f
        quals = ev["quals"]
        exp_ag = [x[0] for x in quals if x[1] == side]
        exp_op = [x[0] for x in quals if x[1] != side]
        status, price, t_entry, src = "pending_delay", None, None, None
        if now >= t_sig + dmin * 60 and now < start:
            price = best_ask(tok0 if side == 0 else tok1)
            t_entry, src = now, "clob_best_ask"
            if price is None:
                status = "skipped_no_price"
            elif band and not (band[0] <= price <= band[1]):
                status = "skipped_price_band"
            else:
                status = "open"
        elif now >= start:
            status = "skipped_started"
        if status == "pending_delay":
            continue      # re-evaluated next run; first_fire is deterministic for t <= now
        outcome = json.loads(outs or "[]")
        con.execute("INSERT INTO paper_picks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, lg, q, outcome[side] if len(outcome) > side else str(side), side, start, t_sig, now,
                     t_entry, price, src, market_fee_rate(fen, frate, now, lg, C.FEE_SCHEDULE), ag, op, json.dumps(exp_ag),
                     json.dumps(exp_op), status, None, None, None,
                     ev["counts"][1] if side else ev["counts"][0], ev["counts"][2] if side else ev["counts"][3], now))
        con.commit()
        print(f"{'*** NEW PICK' if status == 'open' else 'signal'} {status}: {q} -> {outcome[side] if outcome else side} @ {price} ({ag} agree, {op} oppose)")
    # settle
    for cid, side, price, fee in con.execute("""SELECT p.condition_id, p.side, p.entry_price, p.fee_rate FROM paper_picks p
            WHERE p.status='open'""").fetchall():
        r = con.execute("SELECT payout0, payout1 FROM markets WHERE condition_id=?", (cid,)).fetchone()
        if r and r[0] is not None:
            payout = r[0] if side == 0 else r[1]
            con.execute("UPDATE paper_picks SET status='settled', payout=?, pnl=?, settled_at=? WHERE condition_id=?",
                        (payout, bet_pnl(price, payout, fee, C.STAKE), now, cid))
    con.commit()
    cur = con.execute("SELECT * FROM paper_picks ORDER BY t_detected")
    with open(CSV_OUT, "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow([c[0] for c in cur.description])
        wr.writerows(cur.fetchall())
    page = dashboard.build(con, combo, now, expectation())
    print(f"run done {iso(now)}; picks logged in SQLite table paper_picks and {CSV_OUT}; picks page: {page}")


def cmd_dashboard(a):
    combo, _ = load_combo()
    con = connect()
    ensure_picks_table(con)
    print(dashboard.build(con, combo, int(time.time()), expectation()))


def cmd_summary(a):
    con = connect()
    ensure_picks_table(con)
    rows = con.execute("""SELECT strftime('%Y-W%W', t_entry, 'unixepoch'), COUNT(*), AVG(payout), AVG(entry_price),
        SUM(pnl) FROM paper_picks WHERE status='settled' GROUP BY 1 ORDER BY 1""").fetchall()
    exp = {"final": {"holdout": expectation()}} if HOLDOUT_FILE.exists() else None
    L = ["# Paper tracking: weekly summary", "", f"Generated {iso(int(time.time()))}", ""]
    if exp:
        h = exp["final"]["holdout"]
        L += [f"**Backtest expectation (holdout):** ROI {100*h.get('roi', 0):.1f}% "
              f"(95% CI {100*h['ci'][0]:.1f}% to {100*h['ci'][1]:.1f}%), win rate {100*h.get('win_rate', 0):.1f}%, "
              f"{h.get('picks_per_month', 0):.1f} picks/month.", ""]
    L += ["| Week | Picks | Win rate | Avg price | P&L | ROI |", "|---|---|---|---|---|---|"]
    tot_n = tot_p = 0
    for wk, n, wr, ap, pnl in rows:
        tot_n += n
        tot_p += pnl
        L.append(f"| {wk} | {n} | {100*wr:.0f}% | {ap:.2f} | ${pnl:,.0f} | {100*pnl/(n*C.STAKE):.1f}% |")
    if tot_n:
        L += ["", f"**Total:** {tot_n} settled picks, P&L ${tot_p:,.0f}, ROI {100*tot_p/(tot_n*C.STAKE):.1f}%."]
        if exp:
            lo, hi = exp["final"]["holdout"]["ci"]
            live = tot_p / (tot_n * C.STAKE)
            where = "inside" if lo <= live <= hi else "outside"
            L.append(f"Live ROI is **{where}** the backtest's 95% range. With fewer than ~100 picks, "
                     f"expect big swings either way; don't read much into it yet.")
    skipped = con.execute("SELECT status, COUNT(*) FROM paper_picks WHERE status LIKE 'skipped%' GROUP BY 1").fetchall()
    if skipped:
        L += ["", "Signals that fired but could not be entered: " + ", ".join(f"{s}: {n}" for s, n in skipped)]
    C.REPORT_DIR.mkdir(exist_ok=True)
    out = C.REPORT_DIR / "paper_summary.md"
    out.write_text("\n".join(L) + "\n")
    print(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["approve", "run", "today", "summary", "dashboard"])
    ap.add_argument("--no-refresh", action="store_true", help="today: use cached data, no API calls")
    a = ap.parse_args(argv)
    {"approve": cmd_approve, "run": cmd_run, "today": cmd_today, "summary": cmd_summary,
     "dashboard": cmd_dashboard}[a.cmd](a)


if __name__ == "__main__":
    main()
