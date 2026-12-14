"""Which spread / over-under lines count, using only what was known BEFORE the game.

A line counts once at least config.LINE_MIN_PRESTART_USD has been traded on it (aggressor price x size,
pre-game trades only). t_liq is the moment that amount was reached: the backtest and tracker only look at a
line from t_liq on, so a line can't be chosen because of trading that came after the signal.
Game-winner markets are not filtered (one market per game, all liquid).

Two data checks also apply (ok = 0): the line value is missing, or the GAME's result came in less than an hour
after the listed start (the start time is wrong, so "pre-game" trades may be in-game). The game's result time is
taken from its game-winner market (else its latest spread line), never from the line itself: an Over can resolve
early when the total is reached, so using the line's own close would drop early Overs (audit 2, 2026-12-14).
"""
from . import config as C

LINE_TYPES = ("spreads", "totals")

SCHEMA = """CREATE TABLE IF NOT EXISTS line_liquidity (
    condition_id TEXT PRIMARY KEY,
    prestart_usd REAL,      -- aggressor USD traded before game_start (or before `now` for live lines)
    t_liq        INTEGER,   -- when the cumulative amount first reached LINE_MIN_PRESTART_USD (NULL = never)
    ok           INTEGER    -- 1 = line counts
)"""


def liquidity_time(rows, start, min_usd=None):
    """rows: (ts, price, size) sorted by ts. Returns (prestart_usd, t_liq) using only rows with ts < start."""
    min_usd = C.LINE_MIN_PRESTART_USD if min_usd is None else min_usd
    cum, t_liq = 0.0, None
    for ts, p, sz in rows:
        if ts >= start:
            break
        cum += p * sz
        if t_liq is None and cum >= min_usd:
            t_liq = ts
    return cum, t_liq


def line_ok(t_liq, line, game_start, closed_time):
    """closed_time: when the GAME's result came in (see module doc), None while live."""
    return int(t_liq is not None and line is not None and
               (closed_time is None or closed_time >= game_start + C.LINE_MIN_CLOSE_AFTER_START_SEC))


def build_line_liquidity(con, cids=None, now=None):
    """(Re)compute line_liquidity for spread/total markets with a pulled aggressor feed.
    cids: limit to these markets. now: live use - also ignore trades after `now` (they don't exist yet anyway)."""
    con.execute(SCHEMA)
    q = """SELECT m.condition_id, m.game_start,
        COALESCE((SELECT MAX(g.closed_time) FROM markets g WHERE g.event_id = m.event_id AND g.market_type = 'moneyline'),
                 (SELECT MAX(g.closed_time) FROM markets g WHERE g.event_id = m.event_id AND g.market_type = 'spreads'),
                 m.closed_time),
        json_extract(m.raw, '$.line') FROM markets m
        WHERE m.market_type IN ('spreads', 'totals') AND m.game_start IS NOT NULL
        AND EXISTS (SELECT 1 FROM pull_state p WHERE p.condition_id = m.condition_id AND p.kind = 'taker')"""
    mk = con.execute(q).fetchall()
    if cids is not None:
        cids = set(cids)
        mk = [r for r in mk if r[0] in cids]
    out = []
    for cid, start, closed, line in mk:
        cut = start if now is None else min(start, now + 1)
        rows = con.execute("SELECT ts, price, size FROM taker_trades WHERE condition_id = ? AND ts < ? ORDER BY ts",
                           (cid, cut)).fetchall()
        usd, t_liq = liquidity_time(rows, cut)
        out.append((cid, usd, t_liq, line_ok(t_liq, line, start, closed)))
    con.executemany("INSERT OR REPLACE INTO line_liquidity VALUES (?, ?, ?, ?)", out)
    con.commit()
    return out


def gate_series(series, t0):
    """Hide everything before t0 (when the line became liquid). The state the line was in at t0 (from the last
    entry before it) is restamped at t0, so a signal already true then fires at t0, never earlier."""
    if t0 is None:
        return series
    before = [s for s in series if s[0] < t0]
    after = [s for s in series if s[0] >= t0]
    if before and not (after and after[0][0] == t0):
        after = [(t0, before[-1][1])] + after
    return after
