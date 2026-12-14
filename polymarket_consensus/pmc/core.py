"""Pure, time-safe building blocks (no DB, no network) - the code most likely to
leak future data, so everything here is unit-tested in tests/test_time_filters.py.

Conventions
-----------
* Binary market, outcomes 0 and 1. A fill is converted to "side-0 exposure":
  buying outcome 0 or selling outcome 1 increases it; the opposite decreases it.
  Selling an outcome you never bought (shares came from a split) is economically
  the same as buying the other outcome at (1 - price), so this is exact.
* A wallet's NET position E > 0 means it is on side 0, E < 0 on side 1.
* Times are UTC epoch seconds. "Visible at t" means block timestamp <= t.
"""
from bisect import bisect_right

from .timeutil import month_start

# ---------------------------------------------------------------- positions


def side0_delta(outcome_index, side, price, size):
    """Return (delta_side0_shares, side0_price) for one fill."""
    up = (outcome_index == 0) == (side == "BUY")
    p0 = price if outcome_index == 0 else 1.0 - price
    return (size if up else -size), p0


class NetPosition:
    """Net exposure E (side-0 shares), cost basis C (USD) of the current net side, and
    opened_at = time the current net side was opened (from flat or by flipping)."""
    __slots__ = ("E", "C", "opened_at")

    def __init__(self):
        self.E = 0.0
        self.C = 0.0
        self.opened_at = None

    def apply(self, d, p0, t=None):
        if d == 0:
            return
        p_dir = p0 if d > 0 else 1.0 - p0          # price paid for the side we move toward
        if self.E == 0 or (self.E > 0) == (d > 0):  # opening / adding
            if self.E == 0:
                self.opened_at = t
            self.E += d
            self.C += abs(d) * p_dir
        elif abs(d) <= abs(self.E):                 # reducing
            frac = (abs(self.E) - abs(d)) / abs(self.E)
            self.E += d
            self.C *= frac
            if abs(self.E) < 1e-9:
                self.E, self.C, self.opened_at = 0.0, 0.0, None
        else:                                       # flipping to the other side
            rem = abs(d) - abs(self.E)
            self.E = rem if d > 0 else -rem
            self.C = rem * p_dir
            self.opened_at = t

    @property
    def side(self):
        if self.E > 1e-9:
            return 0
        if self.E < -1e-9:
            return 1
        return None


# ---------------------------------------------------------------- expert pools


def ranking_window(month_ts, lookback_months, add_months):
    """[lo, hi) window of RESOLUTION times usable to rank experts for the month
    starting at month_ts. hi == month start: nothing resolved later is visible."""
    return add_months(month_ts, -lookback_months), month_ts


def eligible_for_ranking(closed_time, game_start, lo, hi):
    """A market may be used for ranking only if it had fully resolved before hi."""
    return closed_time is not None and lo <= closed_time < hi and game_start is not None and game_start < hi


def pool_month_for(ts):
    """Which monthly pool applies at decision time ts: the month containing ts."""
    return month_start(ts)


# ---------------------------------------------------------------- signal sweep


def sweep_market(events, start, pools, med_bets, y_values, boundaries=()):
    """Walk one market's pre-game fills in time order and record expert counts.

    events     : list of (ts, wallet, d, p0) sorted by ts; only fills with ts < start are used.
    start      : scheduled game start (known in advance).
    pools      : dict month_ts -> set(wallets) for this pool definition.
    med_bets   : dict month_ts -> dict(wallet -> median bet USD), from the same ranking.
    y_values   : sizes of the "meaningful position" threshold (multiples of median bet).
    boundaries : extra evaluation times (month starts) where pool membership changes.

    Returns {y: list of (ts, quals)} where quals is a list of (wallet, side, opened_at)
    for every pool wallet holding a meaningful position at ts (state AFTER the fills at ts).
    opened_at is when the wallet opened its current net side (a raw position fact, so it
    does not reset when the wallet joins the pool or its median bet changes at a month start).
    med_bets should cover every ranked wallet, not only pool members.
    """
    pos = {}
    out = {y: [] for y in y_values}
    evs = [e for e in events if e[0] < start]
    times = sorted(set([e[0] for e in evs] + [b for b in boundaries if b < start]))
    i = 0
    for t in times:
        while i < len(evs) and evs[i][0] == t:   # apply every fill visible at t
            _, w, d, p0 = evs[i]
            pos.setdefault(w, NetPosition()).apply(d, p0, t)
            i += 1
        m = pool_month_for(t)
        pool = pools.get(m, set())
        mb = med_bets.get(m, {})
        for y in y_values:
            out[y].append((t, [(w, p.side, p.opened_at) for w, p in pos.items()
                               if w in pool and p.side is not None and mb.get(w, 0) > 0
                               and p.C >= y * mb[w]]))
    return out


def counts_at(quals, start, w_sec):
    """(agree0, agree1, any0, any1): agree_s counts meaningful positions on side s that
    were opened within w_sec before start (None = any time); any_s ignores the window
    (used for the 'at most M opposing' rule)."""
    a = [0, 0]
    n = [0, 0]
    for _, s, since in quals:
        n[s] += 1
        if w_sec is None or since >= start - w_sec:
            a[s] += 1
    return a[0], a[1], n[0], n[1]


def first_fire(series, start, w_sec, k, m):
    """First time t < start where some side has >= k agreeing and <= m opposing.
    series: list of (ts, quals) from sweep_market. Returns (ts, side, agree, oppose) or None."""
    for t, quals in series:
        if t >= start:
            break
        a0, a1, n0, n1 = counts_at(quals, start, w_sec)
        c0 = a0 >= k and n1 <= m
        c1 = a1 >= k and n0 <= m
        if c0 and c1:
            if a0 == a1:
                continue
            return (t, 0, a0, n1) if a0 > a1 else (t, 1, a1, n0)
        if c0:
            return t, 0, a0, n1
        if c1:
            return t, 1, a1, n0
    return None


def fire_table(series, start, w_sec, k_values, m_values):
    """Vectorised first_fire for many (K, M) at once. Same rules as first_fire.
    Returns dict (k, m) -> (ts, side, agree, oppose)."""
    import numpy as np
    rows = [(t,) + counts_at(q, start, w_sec) for t, q in series if t < start]
    out = {}
    if not rows:
        return out
    arr = np.array(rows, dtype=np.int64)
    t, a0, a1, n0, n1 = arr.T
    for k in k_values:
        for m in m_values:
            c0 = (a0 >= k) & (n1 <= m)
            c1 = (a1 >= k) & (n0 <= m)
            ok = (c0 & ~c1) | (c1 & ~c0) | (c0 & c1 & (a0 != a1))
            if not ok.any():
                continue
            i = int(np.argmax(ok))
            side = 0 if (c0[i] and (not c1[i] or a0[i] > a1[i])) else 1
            out[(k, m)] = (int(t[i]), side, int(a0[i] if side == 0 else a1[i]),
                           int(n1[i] if side == 0 else n0[i]))
    return out


# ---------------------------------------------------------------- entry pricing


def aggressor_series(taker_rows):
    """Build, per side s, sorted (ts list, price list) of prices a taker paid to get side s.
    taker_rows: iterable of (outcome_index, side, price, ts) - aggressor rows only.
    Taker BUY of outcome s at p -> paid p for s. Taker SELL of the other outcome at q is the
    same as buying s at 1-q."""
    pts = {0: [], 1: []}
    for oi, sd, p, ts in taker_rows:
        if sd == "BUY":
            pts[oi].append((ts, p))
        else:
            pts[1 - oi].append((ts, 1.0 - p))
    out = {}
    for s in (0, 1):
        pts[s].sort()
        out[s] = ([x[0] for x in pts[s]], [x[1] for x in pts[s]])
    return out


def price_at(series_side, tau, max_age, not_before=None):
    """Last aggressor price for a side at or before tau, if not older than max_age.
    not_before: also require the trade to be at or after this time (e.g. the signal: stricter check)."""
    ts, ps = series_side
    j = bisect_right(ts, tau) - 1
    if j < 0 or tau - ts[j] > max_age or (not_before is not None and ts[j] < not_before):
        return None
    return ps[j]


def market_fee_rate(fees_enabled, rate, ts, league, schedule):
    """Fee rate for a fill: the market's own Gamma feeSchedule when known (it is per market and
    historical: old markets show feesEnabled=false), else the dated fallback schedule."""
    if fees_enabled is not None and fees_enabled == fees_enabled:
        return float(rate or 0.0) if fees_enabled else 0.0
    return fee_rate_at(ts, league, schedule)


def fee_rate_at(ts, league, schedule):
    rate = 0.0
    for start, r, leagues in schedule:
        if ts >= start and (leagues is None or league in leagues):
            rate = r
    return rate


def bet_pnl(price, payout, fee_rate, stake=100.0, extra_slippage=0.0):
    """P&L of spending `stake` (incl. taker fee) on a side bought at `price`."""
    p = min(price + extra_slippage, 0.999)
    cost_per_share = p + fee_rate * p * (1.0 - p)
    shares = stake / cost_per_share
    return shares * payout - stake
