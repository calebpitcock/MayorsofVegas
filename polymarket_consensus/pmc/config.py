"""All settings in one place. Values here were fixed BEFORE looking at results
(see DECISIONS.md); changing them after seeing holdout results is not allowed."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = Path(os.environ.get("PMC_DB", DATA_DIR / "pmc.sqlite"))
# Backtest outputs (grid, choice, holdout lock) and reports. PMC_OUT redirects them, e.g. for a
# smoke test, so a test run can never consume the real holdout.
OUT_DIR = Path(os.environ.get("PMC_OUT", DATA_DIR))
REPORT_DIR = Path(os.environ.get("PMC_OUT", ROOT / "reports"))

GAMMA = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

# Leagues -> Gamma series ids. Current ids come from GET /sports (field `series`); older
# seasons live in per-season series found via the events' `series` field (e.g. nfl-2025).
# Category is a setting: add other leagues/series here and pass --leagues.
LEAGUES = {
    "nba": {"series_ids": [10345, 2], "sport": "basketball"},       # nba-2026, nba (older)
    "cbb": {"series_ids": [10470], "sport": "basketball"},          # college basketball
    "nfl": {"series_ids": [12185, 10187], "sport": "football"},     # current, nfl-2025
    "cfb": {"series_ids": [12756, 10210], "sport": "football"},     # current, cfb-2025
}
MARKET_TYPES = ("moneyline",)   # game-winner markets only (DECISIONS 2026-12-14)

# Rate limiting: published limits are 300 req/10s for /v2/trades, 500/10s for /events.
# We run at ~1/3 of the tighter one.
MAX_REQ_PER_SEC = 10.0
FETCH_WORKERS = 8
PAGE_LIMIT = 1000                 # /v2/trades max page size

# ---------------- Expert selection ----------------
LOOKBACK_MONTHS = (3, 6)          # X
SCORES = ("pnl", "roi", "edge")
MIN_RESOLVED_MARKETS = 20
MIN_BUY_NOTIONAL_FOR_ROI = 500.0  # USD; ROI is meaningless on tiny capital
POOLS_OVERALL = (25, 50, 100, 200)
POOLS_LEAGUE = (25, 50)

# Bot / market-maker filter (fixed a priori, applied per lookback window)
BOT_BOTH_SIDES_RATE = 0.5         # bought BOTH outcomes in >=50% of their markets
BOT_TRADES_PER_MARKET = 50        # average trade rows per market
BOT_TOTAL_TRADES = 5000           # trade rows in the window
BOT_THIN_MARGIN = 0.005           # |PnL| / gross volume below 0.5% ...
BOT_THIN_MIN_VOLUME = 50_000      # ... with at least this much volume ...
BOT_THIN_MIN_TRADES = 500         # ... and this many trade rows

# ---------------- Signal grid ----------------
K_VALUES = tuple(range(2, 11))
M_VALUES = (0, 1, 2)
Y_VALUES = (0.5, 1.0, 2.0)
W_HOURS = (1, 6, 24, None)        # None = any time
D_MINUTES = (1, 15, 60)
PRICE_BANDS = (None, (0.10, 0.90))

# ---------------- Entry / settlement ----------------
STAKE = 100.0
TRACK_TZ = "America/Los_Angeles"  # what "today" means for the tracker (assumed Vegas time; change if needed)
MAX_PRICE_AGE_SEC = 6 * 3600      # skip pick if no aggressor trade on our side in last 6h
EXTRA_SLIPPAGE = 0.0              # added on top of the observed taker price (sensitivity knob)

# Taker fee history for sports, from docs.polymarket.com/changelog (fee = C*rate*p*(1-p)).
# (start_epoch_utc, rate, leagues or None=all sports)
FEE_SCHEDULE = [
    (1771372800, 0.03, ("cbb",)),  # 2026-02-18 NCAAB fees enabled; rate not stated -> assume 0.03
    (1774828800, 0.03, None),      # 2026-03-30 Fee Structure V2: all sports (0.03 per Jul 10 entry)
    (1783641600, 0.05, None),      # 2026-07-10 00:00 UTC sports rate 0.03 -> 0.05
]

# ---------------- Selection ----------------
MIN_PICKS_TRAIN = 100
MIN_PICKS_VALID = 30
MIN_PICKS_HOLDOUT = 30
SPLIT_FRACTIONS = (0.6, 0.2, 0.2)
SHORTLIST_SIZE = 10
BOOTSTRAP_N = 2000
SEED = 12345
