"""SQLite cache. One file, WAL mode, resumable per-market pull state."""
import sqlite3
from .config import DB_PATH, DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    condition_id   TEXT PRIMARY KEY,
    event_id       TEXT,
    league         TEXT,
    question       TEXT,
    slug           TEXT,
    market_type    TEXT,
    outcomes       TEXT,      -- JSON list
    token0         TEXT,
    token1         TEXT,
    game_start     INTEGER,   -- epoch sec (scheduled start, known in advance)
    closed_time    INTEGER,   -- epoch sec (when the market closed/resolved)
    closed         INTEGER,
    payout0        REAL,      -- resolution value of outcome 0 (1, 0 or 0.5); NULL if unresolved
    payout1        REAL,
    volume         REAL,
    fees_enabled   INTEGER,
    fee_rate       REAL,      -- CURRENT schedule from Gamma (not historical; see config.FEE_SCHEDULE)
    raw            TEXT
);
CREATE INDEX IF NOT EXISTS ix_m_start ON markets(game_start);
CREATE INDEX IF NOT EXISTS ix_m_closed ON markets(closed_time);
CREATE INDEX IF NOT EXISTS ix_m_event ON markets(event_id);

-- every fill row: taker rows AND maker rows (taker_only=false)
CREATE TABLE IF NOT EXISTS trades (
    condition_id  TEXT NOT NULL,
    wallet        TEXT NOT NULL,
    outcome_index INTEGER NOT NULL,
    side          TEXT NOT NULL,     -- BUY / SELL from this wallet's view
    price         REAL NOT NULL,
    size          REAL NOT NULL,     -- shares
    ts            INTEGER NOT NULL,  -- block timestamp, epoch sec
    tx_hash       TEXT
);
CREATE INDEX IF NOT EXISTS ix_t_cid_ts ON trades(condition_id, ts);
CREATE INDEX IF NOT EXISTS ix_t_wallet ON trades(wallet);

-- aggressor (taker) rows only: used for realistic entry prices
CREATE TABLE IF NOT EXISTS taker_trades (
    condition_id  TEXT NOT NULL,
    outcome_index INTEGER NOT NULL,
    side          TEXT NOT NULL,
    price         REAL NOT NULL,
    size          REAL NOT NULL,
    ts            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tt_cid_ts ON taker_trades(condition_id, ts);

CREATE TABLE IF NOT EXISTS pull_state (
    condition_id TEXT NOT NULL,
    kind         TEXT NOT NULL,      -- 'all' | 'taker'
    rows         INTEGER,
    pulled_at    INTEGER,
    upto_ts      INTEGER,            -- latest trade ts stored (for incremental live pulls)
    PRIMARY KEY (condition_id, kind)
);

CREATE TABLE IF NOT EXISTS event_scan (
    league TEXT, window_start TEXT, window_end TEXT, done_at INTEGER,
    PRIMARY KEY (league, window_start, window_end)
);
"""


def connect(path=None):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path or DB_PATH), timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con
