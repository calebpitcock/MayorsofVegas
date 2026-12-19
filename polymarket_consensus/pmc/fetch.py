"""Pull markets and trades into SQLite. Resumable: re-running skips finished work.

  python -m pmc.fetch markets --start 2026-09-14 --end 2026-12-14
  python -m pmc.fetch trades  --start 2026-09-14 --end 2026-12-14
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from . import api
from .config import GAMMA, DATA_API, LEAGUES, ALL_LEAGUES, MARKET_TYPES, MIN_LINE_VOLUME, PAGE_LIMIT, FETCH_WORKERS
from .db import connect
from .timeutil import parse_ts, add_months, month_start


def _payouts(m):
    """Final payout per outcome from Gamma outcomePrices, only if cleanly resolved."""
    try:
        ps = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    except (ValueError, TypeError):
        return None, None
    if len(ps) != 2 or not m.get("closed"):
        return None, None
    if sorted(ps) in ([0.0, 1.0], [0.5, 0.5]):
        return ps[0], ps[1]
    return None, None


def market_row(m, league, event_id):
    toks = json.loads(m.get("clobTokenIds") or "[]")
    p0, p1 = _payouts(m)
    fs = m.get("feeSchedule") or {}
    return (
        m["conditionId"].lower(), str(event_id), league, m.get("question"), m.get("slug"),
        m.get("sportsMarketType"), m.get("outcomes"),
        toks[0] if len(toks) > 0 else None, toks[1] if len(toks) > 1 else None,
        parse_ts(m.get("gameStartTime")), parse_ts(m.get("closedTime")),
        1 if m.get("closed") else 0, p0, p1, float(m.get("volumeNum") or 0),
        1 if m.get("feesEnabled") else 0, fs.get("rate"), json.dumps(m),
    )


UPSERT_MARKET = """INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(condition_id) DO UPDATE SET closed_time=excluded.closed_time, closed=excluded.closed,
 payout0=excluded.payout0, payout1=excluded.payout1, volume=excluded.volume,
 game_start=excluded.game_start, fees_enabled=excluded.fees_enabled, fee_rate=excluded.fee_rate,
 raw=excluded.raw"""


def keep_market(m, closed, min_volume=True):
    t = m.get("sportsMarketType")
    if t not in MARKET_TYPES or not m.get("conditionId"):
        return False
    # closed lines: total traded must reach the download minimum (live lines: checked by the tracker)
    return closed != "true" or not min_volume or float(m.get("volumeNum") or 0) >= MIN_LINE_VOLUME.get(t, 0)


def scan_events(con, league, start_iso, end_iso, closed="true", min_volume=True):
    """Page through /events/keyset for every series of one league in [start, end)."""
    n_ev = n_mk = 0
    for sid in ALL_LEAGUES[league]["series_ids"]:
        a, b = _scan_series(con, league, sid, start_iso, end_iso, closed, min_volume)
        n_ev += a
        n_mk += b
    return n_ev, n_mk


def _scan_series(con, league, sid, start_iso, end_iso, closed, min_volume=True):
    cur, n_ev, n_mk = None, 0, 0
    while True:
        p = {"series_id": sid, "closed": closed, "end_date_min": start_iso,
             "end_date_max": end_iso, "limit": 100}
        if cur:
            p["after_cursor"] = cur
        j = api.get(f"{GAMMA}/events/keyset", p)
        evs = j.get("events") or []
        rows = []
        for e in evs:
            n_ev += 1
            for m in e.get("markets") or []:
                if keep_market(m, closed, min_volume):
                    rows.append(market_row(m, league, e.get("id")))
        if rows:
            con.executemany(UPSERT_MARKET, rows)
            con.commit()
            n_mk += len(rows)
        cur = j.get("next_cursor")
        if not cur or not evs:
            return n_ev, n_mk


def cmd_markets(args):
    con = connect()
    start = int(datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc).timestamp())
    end = int(datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc).timestamp())
    for lg in args.leagues:
        ms = month_start(start)
        while ms < end:
            a, b = max(ms, start), min(add_months(ms, 1), end)
            ai = datetime.fromtimestamp(a, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            bi = datetime.fromtimestamp(b, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            done = con.execute("SELECT 1 FROM event_scan WHERE league=? AND window_start=? AND window_end=?",
                               (lg, ai, bi)).fetchone()
            if done and not args.refresh:
                print(f"{lg} {ai[:10]}..{bi[:10]} already scanned"); ms = add_months(ms, 1); continue
            ne, nm = scan_events(con, lg, ai, bi)
            con.execute("INSERT OR REPLACE INTO event_scan VALUES (?,?,?,?)", (lg, ai, bi, int(time.time())))
            con.commit()
            print(f"{lg} {ai[:10]}..{bi[:10]}: {ne} events, {nm} {'/'.join(MARKET_TYPES)} markets")
            ms = add_months(ms, 1)


def fetch_trades(cid, taker_only):
    """All trades of one market (cursor pagination, no offset cap in v2)."""
    rows, cur = [], None
    while True:
        p = {"condition": cid, "taker_only": "true" if taker_only else "false"}
        if cur:
            p["cursor"] = cur
        else:
            p["limit"] = PAGE_LIMIT
        j = api.get(f"{DATA_API}/v2/trades", p)
        rows.extend(j.get("data") or [])
        cur = (j.get("pagination") or {}).get("next_cursor")
        if not cur:
            return rows


def _outcome_index(r, tok_map):
    oi = tok_map.get(str(r.get("token_id")))
    if oi is None:
        oi = r.get("outcome_index")
    return oi if oi in (0, 1) else None


def store_trades(con, cid, tok_map, rows, kind):
    con.execute("BEGIN")
    if kind == "all":
        con.execute("DELETE FROM trades WHERE condition_id=?", (cid,))
        data = []
        for r in rows:
            oi = _outcome_index(r, tok_map)
            if oi is None:
                continue
            data.append((cid, r["proxy_wallet"].lower(), oi, r["side"], float(r["price"]),
                         float(r["size"]), int(r["timestamp"]), r.get("transaction_hash")))
        con.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)", data)
    else:
        con.execute("DELETE FROM taker_trades WHERE condition_id=?", (cid,))
        data = []
        for r in rows:
            oi = _outcome_index(r, tok_map)
            if oi is None:
                continue
            data.append((cid, oi, r["side"], float(r["price"]), float(r["size"]), int(r["timestamp"])))
        con.executemany("INSERT INTO taker_trades VALUES (?,?,?,?,?,?)", data)
    upto = max((int(r["timestamp"]) for r in rows), default=None)
    con.execute("INSERT OR REPLACE INTO pull_state VALUES (?,?,?,?,?)",
                (cid, kind, len(data), int(time.time()), upto))
    con.execute("COMMIT")
    return len(data)


def pull_markets_trades(con, todo, force=False, quiet=False, kinds=("all", "taker")):
    """todo: list of (cid, token0, token1). Pulls the 'all' and/or 'taker' feeds."""
    jobs = []
    for cid, t0, t1 in todo:
        for kind in kinds:
            if not force and con.execute("SELECT 1 FROM pull_state WHERE condition_id=? AND kind=?",
                                         (cid, kind)).fetchone():
                continue
            jobs.append((cid, {str(t0): 0, str(t1): 1}, kind))
    if not quiet:
        print(f"{len(jobs)} market-feeds to pull", flush=True)
    t_start, done, nrows = time.time(), 0, 0
    with ThreadPoolExecutor(FETCH_WORKERS) as ex:
        futs = {ex.submit(fetch_trades, cid, kind == "taker"): (cid, tm, kind) for cid, tm, kind in jobs}
        for f in as_completed(futs):
            cid, tm, kind = futs.pop(f)     # drop our reference so the result can be freed
            try:
                rows = f.result()
            except Exception as e:  # leave unmarked -> retried next run
                print(f"FAILED {cid} {kind}: {e}", file=sys.stderr, flush=True)
                continue
            finally:
                f._result = None             # as_completed may still hold the future briefly
            nrows += store_trades(con, cid, tm, rows, kind)
            del rows
            done += 1
            if not quiet and (done % 100 == 0 or done == len(jobs)):
                el = time.time() - t_start
                print(f"  {done}/{len(jobs)} feeds, {nrows:,} rows, {el/60:.1f} min, "
                      f"ETA {el/done*(len(jobs)-done)/60:.1f} min", flush=True)
    return nrows


def cmd_trades(args):
    con = connect()
    start = int(datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc).timestamp())
    end = int(datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc).timestamp())
    q = (f"SELECT condition_id, token0, token1 FROM markets WHERE closed=1 AND game_start>=? "
         f"AND game_start<? AND league IN ({','.join('?'*len(args.leagues))}) "
         f"AND market_type IN ({','.join('?'*len(args.types))}) ORDER BY game_start")
    todo = con.execute(q, (start, end, *args.leagues, *args.types)).fetchall()
    pull_markets_trades(con, todo, force=args.refresh)


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("markets", "trades"):
        s = sub.add_parser(name)
        s.add_argument("--start", required=True)
        s.add_argument("--end", required=True)
        s.add_argument("--leagues", nargs="+", default=list(LEAGUES))
        s.add_argument("--refresh", action="store_true", help="re-pull even if cached")
        s.add_argument("--types", nargs="+", default=list(MARKET_TYPES), help="trades: which bet types")
    a = ap.parse_args(argv)
    {"markets": cmd_markets, "trades": cmd_trades}[a.cmd](a)


if __name__ == "__main__":
    main()
