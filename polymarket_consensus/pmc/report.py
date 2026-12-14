"""Build the HTML report from the grid, the selection and the (single) holdout run.

  python -m pmc.report                    -> reports/report.html            (game winner)
  python -m pmc.report --type spreads     -> reports/report_spreads.html    (also: totals)
"""
import html
import json
import pickle
from datetime import datetime, timezone

from . import config as C
from .backtest import paths, rank_source
from .db import connect

COLORS = {"final": "var(--s1)", "favourite": "var(--s2)", "random_side": "var(--s3)", "top1_expert": "var(--s4)"}
NAMES = {"final": "Consensus model", "favourite": "Always bet favourite", "random_side": "Random side",
         "top1_expert": "Copy #1 expert"}


def d(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d")


def pct(x, nd=1):
    return "–" if x is None or x != x else f"{100 * x:.{nd}f}%"


def ci_txt(ci, n_days=None):
    if not ci or ci[0] != ci[0]:
        return "–", False
    days = f" ({n_days} days)" if n_days else ""
    return f"{pct(ci[0])} to {pct(ci[1])}{days}", ci[0] <= 0 <= ci[1]


def esc(s):
    return html.escape(str(s))


# ------------------------------------------------------------------ SVG charts

def nice_ticks(lo, hi, n=5):
    import math
    span = hi - lo
    raw = span / max(n - 1, 1)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=raw)
    t = math.floor(lo / step) * step
    out = []
    while t <= hi + 1e-9:
        if t >= lo - 1e-9:
            out.append(round(t, 10))
        t += step
    return out


def money(v):
    return f"−${-v:,.0f}" if v < 0 else f"${v:,.0f}"


def line_chart(series, x_label, y_label, fmt_x, fmt_y, width=760, height=320, zero_line=True, int_x=False):
    """series: list of (name, color, [(x, y), ...]). Simple, thin-line SVG with point tooltips."""
    pts = [p for _, _, s in series for p in s]
    if not pts:
        return "<p class='muted'>No data.</p>"
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys + [0]), max(ys + [0])
    if x1 == x0:
        x1 = x0 + 1
    if y1 == y0:
        y1 = y0 + 1
    pad = (y1 - y0) * 0.08
    y0, y1 = y0 - pad, y1 + pad
    L, R, T, B = 64, 150, 16, 44
    W, H = width - L - R, height - T - B
    sx = lambda x: L + (x - x0) / (x1 - x0) * W
    sy = lambda y: T + (1 - (y - y0) / (y1 - y0)) * H
    out = [f"<svg viewBox='0 0 {width} {height}' role='img' aria-label='{esc(y_label)} by {esc(x_label)}'>"]
    for yv in nice_ticks(y0, y1):                         # recessive grid + y ticks
        out.append(f"<line x1='{L}' x2='{L + W}' y1='{sy(yv):.1f}' y2='{sy(yv):.1f}' class='grid'/>"
                   f"<text x='{L - 8}' y='{sy(yv) + 4:.1f}' class='tick' text-anchor='end'>{esc(fmt_y(yv))}</text>")
    xt = sorted({x for x in xs}) if int_x else [x0 + (x1 - x0) * i / 4 for i in range(5)]
    for xv in xt:
        out.append(f"<text x='{sx(xv):.1f}' y='{T + H + 18}' class='tick' text-anchor='middle'>{esc(fmt_x(xv))}</text>")
    if zero_line and y0 < 0 < y1:
        out.append(f"<line x1='{L}' x2='{L + W}' y1='{sy(0):.1f}' y2='{sy(0):.1f}' class='zero'/>")
    out.append(f"<text x='{L + W / 2}' y='{height - 6}' class='axis' text-anchor='middle'>{esc(x_label)}</text>")
    out.append(f"<text x='14' y='{T + H / 2}' class='axis' text-anchor='middle' "
               f"transform='rotate(-90 14 {T + H / 2})'>{esc(y_label)}</text>")
    label_y = []
    for name, color, s in series:
        if not s:
            continue
        path = " ".join(f"{'M' if i == 0 else 'L'}{sx(x):.1f},{sy(y):.1f}" for i, (x, y) in enumerate(s))
        out.append(f"<path d='{path}' fill='none' stroke='{color}' stroke-width='2' "
                   f"stroke-linejoin='round' stroke-linecap='round'/>")
        if len(s) <= 40:
            for x, y in s:
                out.append(f"<circle cx='{sx(x):.1f}' cy='{sy(y):.1f}' r='4' fill='{color}' class='pt'>"
                           f"<title>{esc(name)} · {esc(fmt_x(x))}: {esc(fmt_y(y))}</title></circle>")
        else:   # invisible hit targets so long curves still have tooltips
            step = max(1, len(s) // 60)
            for x, y in s[::step] + [s[-1]]:
                out.append(f"<circle cx='{sx(x):.1f}' cy='{sy(y):.1f}' r='7' fill='transparent'>"
                           f"<title>{esc(name)} · {esc(fmt_x(x))}: {esc(fmt_y(y))}</title></circle>")
        ly = sy(s[-1][1])
        while any(abs(ly - o) < 14 for o in label_y):     # avoid end-label collisions
            ly += 14
        label_y.append(ly)
        out.append(f"<circle cx='{L + W + 10}' cy='{ly:.1f}' r='4' fill='{color}'/>"
                   f"<text x='{L + W + 18}' y='{ly + 4:.1f}' class='lbl'>{esc(name)}</text>")
    out.append("</svg>")
    return "".join(out)


# ------------------------------------------------------------------ report

def stat_cells(s, ci=None):
    if not s or not s.get("picks"):
        return "<td>0</td><td>–</td><td>–</td><td>–</td><td>–</td><td>–</td><td>–</td>"
    ct, zero = ci_txt(ci, s.get("n_days"))
    flag = " <span class='flag' title='Interval includes 0: could be luck'>⚠ includes 0</span>" if zero else ""
    return (f"<td>{s['picks']}</td><td>{pct(s['win_rate'])}</td><td>{pct(s['avg_price'])}</td>"
            f"<td><b>{pct(s['roi'])}</b></td><td>{ct}{flag}</td><td>{money(s['max_dd'])}</td>"
            f"<td>{s['picks_per_month']:.1f}</td>")


def baseline_cells(name, s):
    cells = stat_cells(s, s.get("ci"))
    if name == "random_side" and s.get("picks"):   # expectation of a coin flip: win rate isn't meaningful
        cells = cells.replace(f"<td>{pct(s['win_rate'])}</td>", "<td>(avg)</td>", 1)
    return cells


HEAD = ("<th>Picks</th><th>Win rate</th><th>Avg implied prob.</th><th>ROI</th><th>95% CI (ROI)</th>"
        "<th>Max drawdown</th><th>Picks / month</th>")


def pool_txt(p):
    sc = "overall" if p["scope"] == "all" else "per league"
    return f"top {p['N']} {sc}, {p['score']}, {p['X']}-mo lookback"


def verdict(h, base):
    """Plain-English verdict from holdout numbers only."""
    s, ci = h.get("final", {}), h.get("final_ci")
    if not s or s.get("picks", 0) < C.MIN_PICKS_HOLDOUT:
        return ("Not enough evidence", f"The final settings made only {s.get('picks', 0)} picks in the untouched "
                f"test period (we need at least {C.MIN_PICKS_HOLDOUT}). We can't tell skill from luck.")
    roi = s["roi"]
    fav = base.get("favourite", {}).get("roi")
    beats_fav = fav is None or roi > fav
    if ci and ci[0] > 0 and beats_fav:
        return ("Possible real edge (needs live confirmation)",
                f"On games the model never saw while being tuned, it returned {pct(roi)} per bet, and even the "
                f"pessimistic end of the range ({pct(ci[0])}) is above zero. It also beat simply backing the favourite. "
                f"That's encouraging, but many settings were tried, so treat it as a hypothesis and confirm it with "
                f"paper tracking before risking money.")
    if roi > 0:
        why = (f"the uncertainty range ({ci_txt(ci)[0]}) includes zero" if (not ci or ci[0] <= 0)
               else f"it did not beat simply backing the favourite ({pct(fav)})")
        return ("No proven edge",
                f"The model made {pct(roi)} per bet on the untouched test games ({s['picks']} bets), but {why}. "
                f"With this few bets, a result like this happens by luck too often to call it skill. "
                f"Don't bet real money on it yet; paper-track it.")
    return ("No edge",
            f"On the untouched test games the model lost {pct(-roi)} per bet after fees. Following these experts "
            f"this way doesn't beat the market.")


def top_bettors_html(con, X, score, n=25, mtype="moneyline"):
    """Current month's expert list (same rolling rule as the backtest) with plain stats."""
    from .experts import load_wm, wallet_stats
    from .timeutil import add_months as am
    src, score = rank_source(score, mtype)
    row = con.execute("SELECT MAX(month) FROM pools WHERE lookback=? AND mtype=?", (X, src)).fetchone()
    if not row or row[0] is None:
        return ""
    m = row[0]
    wal = [w for (w,) in con.execute("""SELECT wallet FROM pools WHERE month=? AND lookback=? AND score=?
            AND scope='all' AND mtype=? ORDER BY rank LIMIT ?""", (m, X, score, src, n))]
    wm = load_wm(con)
    if src != "any":
        wm = wm[wm.market_type == src]
    lo = am(m, -X)
    w = wm[(wm.closed_time >= lo) & (wm.closed_time < m) & (wm.game_start < m) & wm.wallet.isin(wal)]
    st = wallet_stats(w)
    # win rate = share of markets where the wallet's final net side won
    net = (w.buy0 - w.sell0) - (w.buy1 - w.sell1)
    won = ((net > 0) & (w.payout0 == 1)) | ((net < 0) & (w.payout1 == 1))
    wr = won.groupby(w.wallet).sum() / (net != 0).groupby(w.wallet).sum().replace(0, float("nan"))
    lg = w.groupby(["wallet", "league"]).size().unstack(fill_value=0)
    rows = []
    for i, wa in enumerate(wal, 1):
        if wa not in st.index:
            continue
        r = st.loc[wa]
        main = lg.loc[wa].idxmax().upper() if wa in lg.index else ""
        rows.append(f"<tr><td>{i}</td><td><a href='https://polymarket.com/profile/{esc(wa)}'>{esc(wa[:6])}…{esc(wa[-4:])}</a></td>"
                    f"<td>{int(r.n_markets)}</td><td>{esc(main)}</td><td>{money(r.pnl)}</td><td>{pct(r.roi)}</td>"
                    f"<td>{pct(wr.get(wa))}</td><td>{money(r.median_bet)}</td></tr>")
    return (f"<section><h2>Top {n} bettors right now</h2><p>Ranked by {esc(score)} on games that finished in the "
            f"{X} months before {d(m)} (bots and market makers removed). This is the list the model would follow "
            f"this month.</p><table><tr><th>#</th><th>Wallet</th><th>Games</th><th>Mostly</th><th>Profit</th>"
            f"<th>ROI</th><th>Win rate</th><th>Typical bet</th></tr>{''.join(rows)}</table></section>")


TYPE_TXT = {"moneyline": "game-winner", "spreads": "point-spread", "totals": "over/under"}


def build(mtype="moneyline"):
    C.REPORT_DIR.mkdir(exist_ok=True)
    con = connect()
    P = paths(mtype)
    grid = pickle.load(open(P["grid"], "rb"))
    meta = grid["meta"]
    choice = json.load(open(P["choice"])) if P["choice"].exists() else None
    hold = json.load(open(P["holdout"])) if P["holdout"].exists() else None
    tt = TYPE_TXT[mtype]
    audit = (C.ROOT / "AUDIT.md").read_text() if (C.ROOT / "AUDIT.md").exists() else None

    n_trades = con.execute(f"""SELECT SUM(p.rows) FROM pull_state p JOIN markets m ON m.condition_id=p.condition_id
        WHERE p.kind='all' AND m.market_type=? AND {C.LINE_OK_SQL}""", (mtype,)).fetchone()[0] or 0
    by_lg = con.execute(f"""SELECT league, COUNT(*), MIN(game_start), MAX(game_start) FROM markets m
        WHERE payout0 IS NOT NULL AND market_type=? AND {C.LINE_OK_SQL} GROUP BY league ORDER BY league""",
                        (mtype,)).fetchall()
    bots = con.execute("""SELECT lookback, reason, AVG(n) FROM bot_log WHERE mtype=? GROUP BY lookback, reason
                          ORDER BY lookback, reason""", (mtype,)).fetchall()

    parts = []
    A = parts.append
    # ---- verdict
    if hold:
        f = hold["final"]
        base = {k: v["holdout"] for k, v in hold["baselines"].items()}
        title, text = verdict({"final": f["holdout"], "final_ci": f["holdout"].get("ci")}, base)
        A(f"<section class='verdict'><h2>Verdict: {esc(title)}</h2><p>{esc(text)}</p></section>")
    else:
        A("<section class='verdict'><h2>Verdict: pending</h2><p>The holdout test has not been run yet.</p></section>")

    # ---- how to read
    A("""<section><h2>How to read this</h2><ul>
<li><b>ROI</b> = profit per $100 bet. +5% means $5 profit per $100 on average, after fees.</li>
<li><b>Avg implied probability</b> = the average price we paid. Paying 60¢ means the market thought the side had a
60% chance. To make money, the <b>win rate</b> has to beat this number by enough to cover fees.</li>
<li><b>95% CI</b> = the range the true ROI plausibly sits in. If it includes 0, the result could be luck (⚠).</li>
<li><b>Train / validation / holdout</b> = three time periods in order. Settings were searched on train, a shortlist
was compared on validation, and the single final choice was run <b>once</b> on holdout, games it never saw.</li>
<li><b>Max drawdown</b> = the worst peak-to-bottom loss in dollars along the way (flat $100 bets).</li></ul></section>""")

    # ---- data
    rows = "".join(f"<tr><td>{esc(lg.upper())}</td><td>{n:,}</td><td>{d(a)} → {d(b)}</td></tr>" for lg, n, a, b in by_lg)
    A(f"""<section><h2>Data</h2><p>{sum(r[1] for r in by_lg):,} resolved {tt} markets and {n_trades:,}
trade rows from Polymarket's public APIs. Backtest period (after the {max(meta['lookbacks'])}-month warm-up used
to rank experts): {meta['n_markets']:,} markets from {d(meta['bt_start'])}. Train &lt; {d(meta['t1'])} ≤ validation
&lt; {d(meta['t2'])} ≤ holdout.</p><table><tr><th>League</th><th>Markets</th><th>Games</th></tr>{rows}</table>""")
    brow = "".join(f"<tr><td>{X} mo</td><td>{esc(r)}</td><td>{v:,.0f}</td></tr>" for X, r, v in bots)
    A(f"""<details><summary>Bot / market-maker filter (average wallets per month)</summary>
<p>Of the wallets with ≥{C.MIN_RESOLVED_MARKETS} resolved markets in the lookback window, these were removed
before ranking. A wallet can trip several rules.</p><table><tr><th>Lookback</th><th>Reason</th><th>Avg wallets</th></tr>{brow}</table></details></section>""")

    # ---- search summary + top combos
    if choice:
        A(f"""<section><h2>The search</h2><p><b>{choice['n_combos_tested']:,}</b> setting combinations were tested.
{choice['n_eligible_train']:,} had at least {C.MIN_PICKS_TRAIN} picks in train, and {choice['n_stable_candidates']:,}
of those had enough neighbouring settings to judge stability. With this many tries, the best-looking train
result is expected to be inflated by luck. That's why the choice was confirmed on validation and then on
holdout.</p><p class='muted'>Rule: {esc(choice['rule'])}.</p>""")
        A("<table class='wide'><tr><th></th><th>K</th><th>M</th><th>Pool</th><th>Y</th><th>W (h)</th><th>D (min)</th>"
          "<th>Price band</th><th>Period</th>" + HEAD + "</tr>")
        for i, r in enumerate(choice["shortlist"], 1):
            p = r["params"]
            chosen = r["key"] == choice["chosen"]["key"]
            mark = "★" if chosen else str(i)
            for j, (lab, s, ci) in enumerate((("train", r["train"], r["train_ci"]),
                                              ("valid (used for selection)", r["valid"], r["valid_ci"]))):
                lead = (f"<td rowspan='2'>{mark}</td><td rowspan='2'>{p['K']}</td><td rowspan='2'>{p['M']}</td>"
                        f"<td rowspan='2'>{esc(pool_txt(p))}</td><td rowspan='2'>{p['Y']}</td><td rowspan='2'>{p['W']}</td>"
                        f"<td rowspan='2'>{p['D']}</td><td rowspan='2'>{esc(p['band'])}</td>") if j == 0 else ""
                A(f"<tr class='{'chosen' if chosen else ''}'>{lead}<td>{lab}</td>{stat_cells(s, ci)}</tr>")
        A("</table><p class='muted'>★ = final choice. K = experts agreeing, M = max experts opposing, "
          "Y = position size vs. that expert's median bet, W = how recently positions were opened before the game, "
          "D = delay before we bet.</p></section>")

    if hold:
        p = hold["params"]
        A(f"""<section><h2>Final settings</h2><p>Bet when at least <b>{p['K']}</b> experts ({esc(pool_txt(p))}) hold
the same side with positions ≥ <b>{p['Y']}×</b> their usual bet, opened within <b>{p['W']}</b> hours of the start,
and at most <b>{p['M']}</b> experts are on the other side. Enter <b>{p['D']}</b> minute(s) later at the market price,
paying the fee. Price band: {esc(p['band'])}.</p>""")
        A("<table><tr><th>Period</th>" + HEAD + "</tr>")
        lab = {"train": "train (searched)", "valid": "validation (used for selection)",
               "holdout": "holdout (run once)"}
        for sp in ("train", "valid", "holdout"):
            s = hold["final"][sp]
            A(f"<tr class='{'chosen' if sp == 'holdout' else ''}'><td>{lab[sp]}</td>{stat_cells(s, s.get('ci'))}</tr>")
        A("</table><p class='muted'>Train and validation numbers are flattered by the search (the best of many "
          "settings was picked). Only the holdout row, and later the paper-tracking results, are fair estimates.</p>")
        if hold.get("slippage"):
            A("<h3>What if our $100 moves the price?</h3><p>Most trades that set our price are small (median "
              "about $10), so a real $100 bet would often fill a bit worse. Same picks, paying 1¢ or 2¢ more per "
              "share:</p><table><tr><th>Extra cost</th><th>Period</th>" + HEAD + "</tr>")
            for slip, d_ in hold["slippage"].items():
                for sp in ("valid", "holdout"):
                    s = d_[sp]
                    A(f"<tr><td>+{float(slip) * 100:.0f}¢</td><td>{sp}</td>{stat_cells(s, s.get('ci'))}</tr>")
            A("</table>")
        pc = json.load(open(P["price_check"])) if P["price_check"].exists() else None
        if pc:
            A("<h3>Stricter price check</h3><p>By default our entry price is the last trade before we enter, which can "
              "be from just before the top bettors' own buying moved the price (a little optimistic). Here the same "
              "rule only accepts a price from a trade made after the signal (skipping the pick if there is none). "
              "Added after the second audit; nothing was re-tuned.</p><table><tr><th>Price rule</th><th>Period</th>"
              + HEAD + "</tr>")
            for name, lab_ in (("default", "last trade (default)"), ("after_signal", "trade after the signal")):
                for sp in ("valid", "holdout"):
                    s = pc[name][sp]
                    A(f"<tr><td>{lab_}</td><td>{sp}</td>{stat_cells(s, s.get('ci'))}</tr>")
            A("</table>")
        A("</section>")

        # ---- baselines
        A("<section><h2>Compared with simple strategies</h2><p>On the same games and the same entry times as the "
          "model (except 'Copy #1 expert', which bets whenever the single top-ranked expert takes a meaningful "
          "position).</p><table><tr><th>Strategy</th><th>Period</th>" + HEAD + "</tr>")
        for name in ("final", "favourite", "random_side", "top1_expert"):
            src = hold["final"] if name == "final" else hold["baselines"][name]
            for sp in ("valid", "holdout"):
                s = src[sp]
                A(f"<tr><td><span class='sw' style='background:{COLORS[name]}'></span>{NAMES[name]}</td>"
                  f"<td>{sp}</td>{baseline_cells(name, s)}</tr>")
        A("</table></section>")

        # ---- equity curve
        series = []
        for name in ("final", "favourite", "random_side", "top1_expert"):
            cum, pts = 0.0, []
            for t, pnl in hold["holdout_curves"].get(name, []):
                cum += pnl
                pts.append((t, cum))
            series.append((NAMES[name], COLORS[name], pts))
        A("<section><h2>Holdout equity curve</h2><p>Cumulative profit from flat $100 bets on the untouched test "
          "period, in order of bet time.</p>"
          + line_chart(series, "Date", "Cumulative profit ($)", d, money) + "</section>")

        # ---- ROI vs K
        series = []
        for sp, col in (("train", "var(--s1)"), ("valid", "var(--s2)"), ("holdout", "var(--s3)")):
            pts = [(int(k), v[sp]["roi"]) for k, v in sorted(hold["roi_vs_k"].items(), key=lambda kv: int(kv[0]))
                   if v[sp].get("picks", 0) >= 10]
            series.append((sp.capitalize(), col, pts))
        A("<section><h2>ROI vs. number of agreeing experts (K)</h2><p>All other settings fixed at the final choice. "
          "Points with fewer than 10 picks are hidden. A real effect should rise (or hold) with K in every period, "
          "not just in train.</p>" + line_chart(series, "K (experts agreeing)", "ROI", lambda v: f"{v:.0f}", pct, int_x=True) + "</section>")
        A("<h3>How often they agree, and how often they're right</h3><p>For each K: how many games had at least K "
          "of these experts on one side (and the opposition limit met), how often that side won, and what the market "
          "price said it should win. Being right more often than the price implies is the edge; being right a lot on "
          "heavy favourites is not.</p><table><tr><th>K</th><th>Period</th><th>Games</th><th>Won</th>"
          "<th>Price implied</th><th>Won − implied</th><th>ROI after fees</th></tr>")
        for k, v in sorted(hold["roi_vs_k"].items(), key=lambda kv: int(kv[0])):
            for sp in ("train", "valid", "holdout"):
                s = v[sp]
                if not s.get("picks"):
                    continue
                A(f"<tr><td>{k}</td><td>{sp}</td><td>{s['picks']}</td><td>{pct(s['win_rate'])}</td>"
                  f"<td>{pct(s['avg_price'])}</td><td>{100 * (s['win_rate'] - s['avg_price']):+.1f} pts</td>"
                  f"<td>{pct(s['roi'])}</td></tr>")
        A("</table>")

        # ---- by sport
        A("<section><h2>Results by league (final settings)</h2><table><tr><th>League</th><th>Period</th>"
          "<th>Picks</th><th>Win rate</th><th>Avg implied prob.</th><th>ROI</th></tr>")
        for sp in ("train", "valid", "holdout"):
            for lg, s in hold["final"][sp]["by_league"].items():
                if s.get("picks"):
                    A(f"<tr><td>{lg.upper()}</td><td>{sp}</td><td>{s['picks']}</td><td>{pct(s['win_rate'])}</td>"
                      f"<td>{pct(s['avg_price'])}</td><td>{pct(s['roi'])}</td></tr>")
        A("</table></section>")

    if hold:
        A(top_bettors_html(con, int(hold["params"]["X"]), hold["params"]["score"], mtype=mtype))
    # ---- assumptions & audit
    A(f"""<section><h2>Key assumptions</h2><ul>
<li>Experts are re-picked every month using only games that had already finished. No hindsight.</li>
<li>Entry price = the last price someone actually paid to buy our side, at or before our entry time (≤6h old),
never the experts' own fills. Taker fee = each market's own published rate (0–5%) × p × (1−p) per share.</li>
<li>Flat $100 per pick. Our own bet's price impact is not modelled (see the +1¢/+2¢ sensitivity above).
Fills by any candidate expert are removed before setting our price ({hold.get('n_expert_prints_dropped', 0) if hold else 0:,} trades dropped).</li>
<li><b>Caveat:</b> before the real run, a pipeline smoke test (different settings) was run on data that overlaps
the holdout weeks, so the holdout isn't perfectly untouched. No rule was changed because of those numbers (see AUDIT.md).
The cleanest test is paper tracking from Dec 15, 2026.</li>
<li>Only {tt} markets in NBA, college basketball, NFL and college football{'' if mtype == 'moneyline' else (': a line only counts once at least $' + format(C.LINE_MIN_PRESTART_USD, ',') + ' has been traded on it before the game, and only from that moment on (so the choice of lines uses nothing that happened later); entry prices must be at most ' + str(C.MAX_PRICE_AGE_SEC_LINES // 60) + ' minutes old; at most one pick per game (the first line to qualify)')}. Full details in DECISIONS.md.</li></ul></section>""")
    A("<section><h2>Independent audit</h2>" + (f"<pre class='audit'>{esc(audit)}</pre>" if audit else
      "<p class='muted'>Audit not yet included.</p>") + "</section>")

    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Polymarket consensus backtest ({tt})</title>
<style>
.viz-root {{ color-scheme: light; --surface-1:#ffffff; --surface-2:#f6f6f6; --text-primary:#191919;
  --text-secondary:#666666; --grid:#e6e6e6; --border:#dddddd;
  --s1:#257de0; --s2:#f47230; --s3:#00b894; --s4:#f2a600; --hl:#eef5fd; --warn:#a15c00; }}
@media (prefers-color-scheme: dark) {{ :root:where(:not([data-theme="light"])) .viz-root {{ color-scheme: dark;
  --surface-1:#191919; --surface-2:#222222; --text-primary:#efefef; --text-secondary:#9c9c9c; --grid:#2e2e2e;
  --border:#383838; --s1:#338ced; --s2:#e76624; --s3:#00a888; --s4:#d28e05; --hl:#1d2a3a; --warn:#fbb315; }} }}
body {{ margin:0; }}
.viz-root {{ background:var(--surface-1); color:var(--text-primary); font:15px/1.5 system-ui,-apple-system,sans-serif;
  max-width:1100px; margin:0 auto; padding:24px; }}
h1 {{ font-size:26px; margin:0 0 4px; }} h2 {{ font-size:19px; margin:28px 0 8px; }}
.muted {{ color:var(--text-secondary); font-size:13px; }}
.verdict {{ background:var(--surface-2); border:1px solid var(--border); border-radius:8px; padding:4px 18px; }}
table {{ border-collapse:collapse; font-size:13px; margin:8px 0; }}
th,td {{ border-bottom:1px solid var(--border); padding:5px 8px; text-align:right; vertical-align:top; }}
th:first-child,td:first-child {{ text-align:left; }} th {{ color:var(--text-secondary); font-weight:600; }}
tr.chosen td {{ background:var(--hl); }}
.flag {{ color:var(--warn); white-space:nowrap; }}
.sw {{ display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:6px; }}
svg {{ width:100%; height:auto; max-width:760px; }}
svg .grid {{ stroke:var(--grid); stroke-width:1; }} svg .zero {{ stroke:var(--text-secondary); stroke-width:1; }}
svg .tick,svg .axis,svg .lbl {{ fill:var(--text-secondary); font-size:12px; }} svg .lbl {{ fill:var(--text-primary); }}
svg .pt {{ stroke:var(--surface-1); stroke-width:2; }}
pre.audit {{ white-space:pre-wrap; background:var(--surface-2); padding:12px; border-radius:6px; font-size:12.5px; }}
</style></head><body><div class="viz-root">
<h1>Polymarket "consensus of experts" backtest: {tt} bets</h1>
<p class="muted">Basketball &amp; American football {tt} markets · generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC · read-only research, no orders placed</p>
{''.join(parts)}
</div></body></html>"""
    out = C.REPORT_DIR / ("report.html" if mtype == "moneyline" else f"report_{mtype}.html")
    out.write_text(page)
    print(out)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", default="moneyline", choices=list(C.MARKET_TYPES))
    build(ap.parse_args().type)
