"""Walk-forward backtest, grid search, selection, and the one-time holdout run.

  python -m pmc.backtest grid      # all combos on TRAIN + VALIDATION markets only
  python -m pmc.backtest select    # stable-region shortlist on train, choose on validation
  python -m pmc.backtest holdout   # final choice + baselines on HOLDOUT, once (locked)
"""
import argparse
import itertools
import json
import pickle
import time
from multiprocessing import Pool

import numpy as np
import pandas as pd

from . import config as C
from .core import (aggressor_series, bet_pnl, fire_table, market_fee_rate, price_at,
                   side0_delta, sweep_market)
from .db import connect
from .lines import SCHEMA as LIQ_SCHEMA, gate_series
from .timeutil import add_months, iso, month_start

GRID_FILE = C.OUT_DIR / "grid.pkl"
CHOICE_FILE = C.OUT_DIR / "final_choice.json"
HOLDOUT_FILE = C.OUT_DIR / "holdout_result.json"


def paths(mtype="moneyline"):
    """Output files per bet type. Game winner (moneyline) keeps the original names."""
    sfx = "" if mtype == "moneyline" else f"_{mtype}"
    return dict(grid=C.OUT_DIR / f"grid{sfx}.pkl", choice=C.OUT_DIR / f"final_choice{sfx}.json",
                holdout=C.OUT_DIR / f"holdout_result{sfx}.json", csv=C.OUT_DIR / f"grid_train_valid{sfx}.csv",
                price_check=C.OUT_DIR / f"price_check{sfx}.json")

PICK_DTYPE = [("mi", "i4"), ("side", "i1"), ("t_fire", "i8"), ("tau", "i8"), ("price", "f8"),
              ("payout", "f8"), ("pnl", "f8"), ("agree", "i2"), ("oppose", "i2")]
KEY_FIELDS = ("X", "score", "scope", "N", "Y", "W", "K", "M", "D", "band")

G = {}   # shared, read-only context for worker processes (fork)


# ------------------------------------------------------------------ context


def scores_for(mtype):
    """Ranking scores. For spreads/totals also test experts ranked on ALL bet types combined ('roi@any')."""
    return list(C.SCORES) + ([] if mtype == "moneyline" else [f"{s}@any" for s in C.SCORES])


def rank_source(score, mtype):
    return ("any", score[:-4]) if score.endswith("@any") else (mtype, score)


def pooldefs(lookbacks, mtype="moneyline"):
    out = []
    for X in lookbacks:
        for score in scores_for(mtype):
            out += [(X, score, "all", n) for n in C.POOLS_OVERALL]
            out += [(X, score, "league", n) for n in C.POOLS_LEAGUE]
    return out


def load_context(con, lookbacks, mtype="moneyline"):
    con.execute(LIQ_SCHEMA)
    mk = pd.read_sql("""SELECT m.condition_id, m.event_id, m.league, m.game_start, m.closed_time, m.payout0, m.payout1,
        m.fees_enabled, m.fee_rate, l.t_liq FROM markets m LEFT JOIN line_liquidity l ON l.condition_id = m.condition_id
        WHERE m.payout0 IS NOT NULL AND m.game_start IS NOT NULL
        AND m.market_type = :mt AND """ + C.LINE_OK_SQL + """
        AND EXISTS (SELECT 1 FROM pull_state p WHERE p.condition_id=m.condition_id AND p.kind='all')
        AND EXISTS (SELECT 1 FROM pull_state p WHERE p.condition_id=m.condition_id AND p.kind='taker')
        ORDER BY m.game_start""", con, params={"mt": mtype})
    lo = int(mk.game_start.min())
    first_full = month_start(lo) if lo == month_start(lo) else add_months(month_start(lo), 1)
    bt_start = add_months(first_full, max(lookbacks))
    test = mk[mk.game_start >= bt_start].reset_index(drop=True)
    if test.empty:
        raise SystemExit(f"No markets after warm-up (backtest would start {iso(bt_start)}). Pull more history.")
    n = len(test)
    i1, i2 = int(n * C.SPLIT_FRACTIONS[0]), int(n * (C.SPLIT_FRACTIONS[0] + C.SPLIT_FRACTIONS[1]))
    t1, t2 = int(test.game_start.iloc[i1]), int(test.game_start.iloc[i2])
    test["split"] = np.where(test.game_start < t1, "train", np.where(test.game_start < t2, "valid", "holdout"))

    pools, union = {}, {}
    srcs = (mtype,) if mtype == "moneyline" else (mtype, "any")
    for month, X, score, scope, rk, w, mt in con.execute(
            f"SELECT month, lookback, score, scope, rank, wallet, mtype FROM pools WHERE mtype IN ({','.join('?' * len(srcs))})",
            srcs):
        if X not in lookbacks:
            continue
        if mt == "any":
            score = f"{score}@any"
        sizes = (1,) + (C.POOLS_OVERALL if scope == "all" else C.POOLS_LEAGUE)
        for N in sizes:
            if rk <= N:
                pools.setdefault((X, score, scope, N), {}).setdefault(month, set()).add(w)
                union.setdefault((X, score, scope, N), set()).add(w)
    med = {}
    for month, X, w, mb, mt in con.execute(
            f"SELECT month, lookback, wallet, median_bet, mtype FROM median_bets WHERE mtype IN ({','.join('?' * len(srcs))})",
            srcs):
        med.setdefault((X, mt), {}).setdefault(month, {})[w] = mb
    cand = set().union(*union.values()) if union else set()

    con.execute("DROP TABLE IF EXISTS temp.cand")
    con.execute("CREATE TEMP TABLE cand(wallet TEXT PRIMARY KEY)")
    con.executemany("INSERT INTO temp.cand VALUES (?)", [(w,) for w in cand])
    events, own = {}, set()
    for cid, ts, w, oi, sd, p, sz in con.execute("""
            SELECT t.condition_id, t.ts, t.wallet, t.outcome_index, t.side, t.price, t.size
            FROM trades t JOIN temp.cand c ON c.wallet=t.wallet
            JOIN markets m ON m.condition_id=t.condition_id
            WHERE m.game_start >= ? AND t.ts < m.game_start AND m.market_type = ? AND m.payout0 IS NOT NULL
            ORDER BY t.condition_id, t.ts""", (bt_start, mtype)):
        d, p0 = side0_delta(oi, sd, p, sz)
        events.setdefault(cid, []).append((ts, w, d, p0))
        own.add((cid, ts, oi, sd, round(p, 6), round(sz, 6)))
    # Our entry price must never be an expert's own fill: drop taker rows that match a fill by ANY
    # candidate expert wallet (same market, second, outcome, side, price, size). Conservative.
    taker, n_drop = {}, 0
    for cid, oi, sd, p, sz, ts in con.execute("""
            SELECT t.condition_id, t.outcome_index, t.side, t.price, t.size, t.ts FROM taker_trades t
            JOIN markets m ON m.condition_id=t.condition_id
            WHERE m.game_start >= ? AND t.ts < m.game_start AND m.market_type = ? AND m.payout0 IS NOT NULL""",
            (bt_start, mtype)):
        if (cid, ts, oi, sd, round(p, 6), round(sz, 6)) in own:
            n_drop += 1
            continue
        taker.setdefault(cid, []).append((oi, sd, p, ts))
    agg = {cid: aggressor_series(rows) for cid, rows in taker.items()}
    return dict(test=test, bt_start=bt_start, t1=t1, t2=t2, pools=pools, union=union, med=med,
                events=events, agg=agg, lookbacks=lookbacks, n_expert_prints_dropped=n_drop, mtype=mtype)


# ------------------------------------------------------------------ simulation


def run_pooldef(args):
    """Simulate every (Y, W, K, M, D, band) for one pool definition on the given splits."""
    pkey, splits, ys, ws, ks, ms, ds, bands = args[:8]
    slip = args[8] if len(args) > 8 else C.EXTRA_SLIPPAGE
    after_signal = len(args) > 9 and args[9]      # stricter check: entry price from a trade after the signal
    X, score, scope, N = pkey
    test = G["test"]
    res = {}
    for mi in np.flatnonzero(test.split.isin(splits).values):
        row = test.iloc[mi]
        cid, lg, start = row.condition_id, row.league, int(row.game_start)
        pk = (X, score, "all" if scope == "all" else lg, N)
        union = G["union"].get(pk)
        if not union:
            continue
        evs = [e for e in G["events"].get(cid, ()) if e[1] in union]
        agg = G["agg"].get(cid)
        if not evs or agg is None:
            continue
        bounds, b = [], add_months(month_start(evs[0][0]), 1)
        while b < start:
            bounds.append(b)
            b = add_months(b, 1)
        series = sweep_market(evs, start, G["pools"].get(pk, {}),
                              G["med"].get((X, rank_source(score, G["mtype"])[0]), {}), ys, bounds)
        t_liq = None if G["mtype"] == "moneyline" else int(row.t_liq)
        for y in ys:
            ser = gate_series(series[y], t_liq)     # lines: nothing before the line was liquid
            for w in ws:
                ft = fire_table(ser, start, None if w is None else w * 3600, ks, ms)
                for (k, m), (tf, side, ag, op) in ft.items():
                    for dmin in ds:
                        tau = tf + dmin * 60
                        if tau >= start:          # entry must happen before the game starts
                            continue
                        p = price_at(agg[side], tau, C.price_age(G["mtype"]), tf if after_signal else None)
                        if p is None:
                            continue
                        payout = row.payout0 if side == 0 else row.payout1
                        fee = market_fee_rate(row.fees_enabled, row.fee_rate, tau, lg, C.FEE_SCHEDULE)
                        pnl = bet_pnl(p, payout, fee, C.STAKE, slip)
                        for band in bands:
                            if band is not None and not (band[0] <= p <= band[1]):
                                continue
                            res.setdefault((X, score, scope, N, y, w, k, m, dmin, band), []).append(
                                (mi, side, tf, tau, p, payout, pnl, ag, op))
    out = {k: np.array(v, dtype=PICK_DTYPE) for k, v in res.items()}
    if G["mtype"] != "moneyline":
        out = {k: one_per_game(v) for k, v in out.items()}
    return out


def one_per_game(p):
    """Spreads/totals have many lines per game: keep only the first pick (earliest entry) per game."""
    if len(p) == 0:
        return p
    p = np.sort(p, order="tau")
    ev = G["test"].event_id.values[p["mi"]]
    _, first = np.unique(ev, return_index=True)
    return np.sort(p[np.sort(first)], order="tau")


def run_many(jobs, procs=4):
    out = {}
    if procs > 1:
        with Pool(procs) as pool:
            for r in pool.imap_unordered(run_pooldef, jobs):
                out.update(r)
    else:
        for j in jobs:
            out.update(run_pooldef(j))
    return out


# ------------------------------------------------------------------ statistics


def max_drawdown(pnl_sorted):
    if len(pnl_sorted) == 0:
        return 0.0
    eq = np.cumsum(pnl_sorted)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    return float(np.max(peak - eq))


def stats(p, test, split=None):
    if split is not None:
        p = p[test.split.values[p["mi"]] == split]
    n = len(p)
    if n == 0:
        return dict(picks=0)
    p = np.sort(p, order="tau")
    months = max((p["tau"][-1] - p["tau"][0]) / (30.44 * 86400), 1.0)
    return dict(picks=n, win_rate=float(np.mean(p["payout"])), avg_price=float(np.mean(p["price"])),
                roi=float(p["pnl"].sum() / (n * C.STAKE)), pnl=float(p["pnl"].sum()),
                max_dd=max_drawdown(p["pnl"]), picks_per_month=n / months)


def boot_ci(p, n_boot=C.BOOTSTRAP_N, seed=C.SEED):
    """95% CI of ROI, resampling whole days (same-day picks are not independent)."""
    if len(p) < 2:
        return (float("nan"), float("nan"))
    days = p["tau"] // 86400
    u, inv = np.unique(days, return_inverse=True)
    s = np.bincount(inv, weights=p["pnl"])
    c = np.bincount(inv)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(u), size=(n_boot, len(u)))
    roi = s[idx].sum(1) / (c[idx].sum(1) * C.STAKE)
    return float(np.percentile(roi, 2.5)), float(np.percentile(roi, 97.5))


def key_dict(k):
    d = dict(zip(KEY_FIELDS, k))
    d["W"] = "any" if d["W"] is None else d["W"]
    d["band"] = "none" if d["band"] is None else f"{d['band'][0]:.2f}-{d['band'][1]:.2f}"
    return d


# ------------------------------------------------------------------ commands


def all_keys(lookbacks, mtype="moneyline"):
    keys = []
    for (X, score, scope, N) in pooldefs(lookbacks, mtype):
        for y, w, k, m, d, b in itertools.product(C.Y_VALUES, C.W_HOURS, C.K_VALUES, C.M_VALUES,
                                                  C.D_MINUTES, C.PRICE_BANDS):
            keys.append((X, score, scope, N, y, w, k, m, d, b))
    return keys


def cmd_grid(a):
    P = paths(a.type)
    if P["holdout"].exists():
        raise SystemExit("Holdout already run - the grid is frozen (no re-searching after seeing holdout).")
    con = connect()
    t0 = time.time()
    G.update(load_context(con, a.lookbacks, a.type))
    test = G["test"]
    print(f"backtest markets from {iso(G['bt_start'])}: {len(test)} "
          f"(train<{iso(G['t1'])}<=valid<{iso(G['t2'])}<=holdout); "
          f"context loaded in {time.time()-t0:.0f}s", flush=True)
    jobs = [(pk, ("train", "valid"), C.Y_VALUES, C.W_HOURS, C.K_VALUES, C.M_VALUES, C.D_MINUTES, C.PRICE_BANDS)
            for pk in pooldefs(a.lookbacks, a.type)]
    picks = run_many(jobs, a.procs)
    keys = all_keys(a.lookbacks, a.type)
    rows = []
    for k in keys:
        p = picks.get(k, np.array([], dtype=PICK_DTYPE))
        d = key_dict(k)
        for sp in ("train", "valid"):
            for f, v in stats(p, test, sp).items():
                d[f"{sp}_{f}"] = v
        rows.append(d)
    df = pd.DataFrame(rows)
    C.OUT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(P["csv"], index=False)
    meta = dict(n_combos=len(keys), mtype=a.type, bt_start=G["bt_start"], t1=G["t1"], t2=G["t2"], lookbacks=a.lookbacks,
                n_expert_prints_dropped=G["n_expert_prints_dropped"],
                n_markets=len(test), split_counts=test.split.value_counts().to_dict(), runtime_s=time.time() - t0)
    with open(P["grid"], "wb") as f:
        pickle.dump(dict(picks=picks, meta=meta,
                         test=test[["condition_id", "event_id", "league", "game_start", "split"]]), f)
    print(f"{len(keys)} combos simulated in {time.time()-t0:.0f}s; "
          f"{(df.train_picks >= C.MIN_PICKS_TRAIN).sum()} have >= {C.MIN_PICKS_TRAIN} train picks", flush=True)


def neighbors(k, lookbacks):
    X, score, scope, N, y, w, kk, m, d, b = k
    axes = {3: C.POOLS_OVERALL if scope == "all" else C.POOLS_LEAGUE, 4: C.Y_VALUES, 5: C.W_HOURS,
            6: C.K_VALUES, 7: C.M_VALUES, 8: C.D_MINUTES}
    out = []
    for pos, vals in axes.items():
        i = list(vals).index(k[pos])
        for j in (i - 1, i + 1):
            if 0 <= j < len(vals):
                nk = list(k)
                nk[pos] = vals[j]
                out.append(tuple(nk))
    return out


def sig_of(p, test):
    p = p[test.split.values[p["mi"]] == "train"]
    return hash((p["mi"].tobytes(), p["side"].tobytes(), p["tau"].tobytes()))


def cmd_select(a):
    P = paths(a.type)
    if P["holdout"].exists():
        raise SystemExit("Holdout already run - selection is frozen (no tuning after seeing holdout).")
    with open(P["grid"], "rb") as f:
        g = pickle.load(f)
    picks, test, meta = g["picks"], g["test"], g["meta"]
    lookbacks = meta["lookbacks"]
    tr = {}
    for k, p in picks.items():
        s = stats(p, test, "train")
        if s["picks"]:
            tr[k] = s
    cands = []
    for k, s in tr.items():
        if s["picks"] < C.MIN_PICKS_TRAIN:
            continue
        own_sig = sig_of(picks[k], test)
        nb, sigs = [], {own_sig}
        for n in neighbors(k, lookbacks):
            if n in tr and tr[n]["picks"] >= C.MIN_PICKS_VALID:
                sg = sig_of(picks[n], test)
                if sg not in sigs:          # a neighbour making identical bets is not independent support
                    sigs.add(sg)
                    nb.append(tr[n]["roi"])
        if len(nb) < 2:
            continue   # isolated: can't tell a stable region from a spike
        cands.append((float(np.mean([s["roi"]] + nb)), k, s, len(nb), float(np.min(nb))))
    cands.sort(key=lambda x: -x[0])
    # collapse settings that make exactly the same train bets (e.g. a price band that never binds)
    short, seen = [], set()
    for c in cands:
        sig = sig_of(picks[c[1]], test)
        if sig in seen:
            continue
        seen.add(sig)
        short.append(c)
        if len(short) == C.SHORTLIST_SIZE:
            break
    rows = []
    for smooth, k, s, nnb, nbmin in short:
        v = stats(picks[k], test, "valid")
        pt = picks[k][test.split.values[picks[k]["mi"]] == "train"]
        pv = picks[k][test.split.values[picks[k]["mi"]] == "valid"]
        rows.append(dict(key=list(k), params=key_dict(k), smoothed_train_roi=smooth, neighbors=nnb,
                         worst_neighbor_roi=nbmin, train=s, train_ci=boot_ci(pt), valid=v,
                         valid_ci=boot_ci(pv) if len(pv) else None))
    ok = [r for r in rows if r["valid"]["picks"] >= C.MIN_PICKS_VALID]
    if not ok:
        raise SystemExit("No shortlisted combo has enough validation picks; nothing to choose.")
    best = max(ok, key=lambda r: r["valid"]["roi"])
    choice = dict(chosen=best, shortlist=rows, n_combos_tested=meta["n_combos"], lookbacks=lookbacks, mtype=a.type,
                  n_eligible_train=sum(1 for c in tr.values() if c["picks"] >= C.MIN_PICKS_TRAIN),
                  n_stable_candidates=len(cands), chosen_at=int(time.time()),
                  split_ids={sp: sorted(test.condition_id[test.split == sp]) for sp in ("train", "valid", "holdout")},
                  rule="shortlist top %d by MEAN train ROI of combo + >=2 neighbours that make different bets; "
                       "choose highest validation ROI "
                       "with >= %d validation picks" % (C.SHORTLIST_SIZE, C.MIN_PICKS_VALID))
    with open(P["choice"], "w") as f:
        json.dump(choice, f, indent=1, default=str)
    print(json.dumps(best["params"]), "train ROI %.3f valid ROI %.3f" % (best["train"]["roi"], best["valid"]["roi"]))


def baselines_for(picks_final, test):
    """Favourite and random side at the SAME markets and entry times as the final combo."""
    fav, rnd = [], []
    for r in picks_final:
        row = test.iloc[r["mi"]]
        agg = G["agg"][row.condition_id]
        pr = [price_at(agg[s], r["tau"], C.price_age(G["mtype"])) for s in (0, 1)]
        fee = market_fee_rate(row.fees_enabled, row.fee_rate, r["tau"], row.league, C.FEE_SCHEDULE)
        pays = (row.payout0, row.payout1)
        res = [None if pr[s] is None else bet_pnl(pr[s], pays[s], fee, C.STAKE, C.EXTRA_SLIPPAGE) for s in (0, 1)]
        if pr[0] is not None and pr[1] is not None:
            s = 0 if pr[0] >= pr[1] else 1
            fav.append((r["mi"], s, r["t_fire"], r["tau"], pr[s], pays[s], res[s], 0, 0))
            rnd.append((r["mi"], -1, r["t_fire"], r["tau"], 0.5 * (pr[0] + pr[1]), 0.5,
                        0.5 * (res[0] + res[1]), 0, 0))
    return np.array(fav, dtype=PICK_DTYPE), np.array(rnd, dtype=PICK_DTYPE)


def summarize(p, test, split):
    s = stats(p, test, split)
    sub = p[test.split.values[p["mi"]] == split] if len(p) else p
    s["ci"] = boot_ci(sub) if len(sub) else None
    s["n_days"] = int(len(np.unique(sub["tau"] // 86400))) if len(sub) else 0
    s["by_league"] = {lg: stats(sub[test.league.values[sub["mi"]] == lg], test) for lg in sorted(set(test.league))}
    return s


def cmd_holdout(a):
    P = paths(a.type)
    if P["holdout"].exists() and not a.force_rerun:
        raise SystemExit(f"{P['holdout']} exists: the holdout was already used once.")
    choice = json.load(open(P["choice"]))
    k = tuple(choice["chosen"]["key"])
    X, score, scope, N, y, w, kk, m, dmin, band = k
    band = tuple(band) if band else None
    lookbacks = choice.get("lookbacks") or sorted({X} | set(C.LOOKBACK_MONTHS))
    con = connect()
    G.update(load_context(con, lookbacks, a.type))
    test = G["test"]
    for sp, ids in choice["split_ids"].items():   # same markets, same split as when the choice was made
        if sorted(test.condition_id[test.split == sp]) != ids:
            raise SystemExit(f"{sp} market set differs from the grid run (database changed?). Refusing to run.")
    splits = ("train", "valid", "holdout")
    final = run_pooldef(((X, score, scope, N), splits, (y,), (w,), (kk,), (m,), (dmin,), (band,)))
    p = final.get((X, score, scope, N, y, w, kk, m, dmin, band), np.array([], dtype=PICK_DTYPE))
    top1 = run_pooldef(((X, score, scope, 1), splits, (y,), (w,), (1,), (99,), (dmin,), (band,)))
    p1 = top1.get((X, score, scope, 1, y, w, 1, 99, dmin, band), np.array([], dtype=PICK_DTYPE))
    fav, rnd = baselines_for(p, test)
    slippage = {}
    for slip in (0.01, 0.02):     # price-impact sensitivity: pay 1c / 2c more than the observed taker price
        r = run_pooldef(((X, score, scope, N), splits, (y,), (w,), (kk,), (m,), (dmin,), (band,), slip))
        ps = r.get((X, score, scope, N, y, w, kk, m, dmin, band), np.array([], dtype=PICK_DTYPE))
        slippage[str(slip)] = {sp: summarize(ps, test, sp) for sp in splits}
    # ROI vs K (other settings fixed) on every split, for the report chart
    vk = run_pooldef(((X, score, scope, N), splits, (y,), (w,), C.K_VALUES, (m,), (dmin,), (band,)))
    roi_vs_k = {}
    for kv in C.K_VALUES:
        pk = vk.get((X, score, scope, N, y, w, kv, m, dmin, band), np.array([], dtype=PICK_DTYPE))
        roi_vs_k[kv] = {sp: stats(pk, test, sp) for sp in splits}
    out = dict(params=key_dict(k), key=list(k), run_at=int(time.time()),
               bt_start=G["bt_start"], t1=G["t1"], t2=G["t2"],
               split_counts=test.split.value_counts().to_dict(),
               final={sp: summarize(p, test, sp) for sp in splits},
               baselines={name: {sp: summarize(bp, test, sp) for sp in splits}
                          for name, bp in (("favourite", fav), ("random_side", rnd), ("top1_expert", p1))},
               roi_vs_k=roi_vs_k, slippage=slippage,
               n_expert_prints_dropped=G["n_expert_prints_dropped"],
               holdout_curves={name: [(int(r["tau"]), float(r["pnl"])) for r in np.sort(bp, order="tau")
                                      if test.split.iloc[r["mi"]] == "holdout"]
                               for name, bp in (("final", p), ("favourite", fav), ("random_side", rnd),
                                                ("top1_expert", p1))},
               holdout_picks=[dict(cid=test.condition_id.iloc[r["mi"]], league=test.league.iloc[r["mi"]],
                                   side=int(r["side"]), t_fire=int(r["t_fire"]), tau=int(r["tau"]),
                                   price=float(r["price"]), payout=float(r["payout"]), pnl=float(r["pnl"]),
                                   agree=int(r["agree"]), oppose=int(r["oppose"]))
                              for r in np.sort(p, order="tau") if test.split.iloc[r["mi"]] == "holdout"])
    out["mtype"] = a.type
    with open(P["holdout"], "w") as f:
        json.dump(out, f, indent=1, default=str)
    h = out["final"]["holdout"]
    print(f"HOLDOUT: {h.get('picks', 0)} picks, ROI {h.get('roi', float('nan')):.3f}, CI {h.get('ci')}")


def cmd_price_check(a):
    """Audit 2 (2026-12-14): re-run the LOCKED final rule requiring the entry price to come from a trade at or
    after the signal (the default allows the last trade before it). A check, not a new choice: nothing is re-tuned
    and the holdout result file is not touched."""
    P = paths(a.type)
    choice = json.load(open(P["choice"]))
    k = tuple(choice["chosen"]["key"])
    X, score, scope, N, y, w, kk, m, dmin, band = k
    band = tuple(band) if band else None
    lookbacks = choice.get("lookbacks") or sorted({X} | set(C.LOOKBACK_MONTHS))
    G.update(load_context(connect(), lookbacks, a.type))
    # exactly the games (and split) the choice was made on; games that finished since then are left out
    split_of = {cid: sp for sp, ids in choice["split_ids"].items() for cid in ids}
    test = G["test"][G["test"].condition_id.isin(split_of)].reset_index(drop=True)
    if len(test) != len(split_of):
        raise SystemExit("some games of the original run are missing from the database. Refusing to run.")
    test["split"] = test.condition_id.map(split_of)
    G["test"] = test
    splits = ("train", "valid", "holdout")
    out = {}
    for name, strict in (("default", False), ("after_signal", True)):
        r = run_pooldef(((X, score, scope, N), splits, (y,), (w,), (kk,), (m,), (dmin,), (band,),
                         C.EXTRA_SLIPPAGE, strict))
        ps = r.get((X, score, scope, N, y, w, kk, m, dmin, band), np.array([], dtype=PICK_DTYPE))
        out[name] = {sp: summarize(ps, test, sp) for sp in splits}
    out.update(params=key_dict(k), mtype=a.type, run_at=int(time.time()))
    json.dump(out, open(P["price_check"], "w"), indent=1, default=str)
    for name in ("default", "after_signal"):
        print(name, {sp: (out[name][sp].get("picks"), round(out[name][sp].get("roi", float("nan")), 3))
                     for sp in splits})


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["grid", "select", "holdout", "price_check"])
    ap.add_argument("--lookbacks", nargs="+", type=int, default=list(C.LOOKBACK_MONTHS))
    ap.add_argument("--procs", type=int, default=4)
    ap.add_argument("--type", default="moneyline", choices=list(C.MARKET_TYPES), help="bet type to backtest")
    ap.add_argument("--force-rerun", action="store_true",
                    help="re-run holdout (only to fix a BUG; must be logged in DECISIONS.md)")
    a = ap.parse_args(argv)
    {"grid": cmd_grid, "select": cmd_select, "holdout": cmd_holdout, "price_check": cmd_price_check}[a.cmd](a)


if __name__ == "__main__":
    main()
