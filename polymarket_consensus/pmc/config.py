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
# Extra leagues for the leaderboard tracker only (pmc/leaderboard.py); the main tracker, backtest and expert lists
# keep LEAGUES above, whose rules were tested on those four. Series ids from GET /sports, 2026-12-19.
# Soccer game winners are three Yes/No markets per game (each team to win, draw); see tracker.labels.
EXTRA_LEAGUES = {
    "nhl": {"series_ids": [10346], "sport": "hockey"},
    "mlb": {"series_ids": [3], "sport": "baseball"},
    "wnba": {"series_ids": [10105], "sport": "basketball"},
    "mls": {"series_ids": [10189], "sport": "soccer"},
    "epl": {"series_ids": [10188], "sport": "soccer"},             # Premier League
    "lal": {"series_ids": [10193], "sport": "soccer"},             # La Liga
    "bun": {"series_ids": [10194], "sport": "soccer"},             # Bundesliga
    "sea": {"series_ids": [10203], "sport": "soccer"},             # Serie A
    "fl1": {"series_ids": [10195], "sport": "soccer"},             # Ligue 1
    "ucl": {"series_ids": [10204], "sport": "soccer"},             # Champions League
    "atp": {"series_ids": [10365], "sport": "tennis"},
    "wta": {"series_ids": [10366], "sport": "tennis"},
    "ufc": {"series_ids": [38], "sport": "mma"},
}
ALL_LEAGUES = {**LEAGUES, **EXTRA_LEAGUES}
MARKET_TYPES = ("moneyline", "spreads", "totals")   # game winner, point spread, over/under
# Spreads/totals come as ~30 lines per game; most are empty. DOWNLOAD filter only: closed lines with at least
# this much FINAL volume were downloaded. Final volume includes in-game trading, so it must never decide which
# lines the backtest uses (that would leak the game: audit 2026-12-14). Final volume >= pre-game taker volume
# (checked on 1,500 lines, 1 exception), so every line that passes the rule below was downloaded.
MIN_LINE_VOLUME = {"moneyline": 0, "spreads": 2000, "totals": 2000}
# Which spread/total lines count (rankings, backtest, tracker): only lines where at least this much was traded
# (taker price x size) BEFORE the game, and only from the moment that amount was reached (t_liq). See pmc/lines.py.
LINE_MIN_PRESTART_USD = 2000
LINE_MIN_CLOSE_AFTER_START_SEC = 3600   # data check: a line that closed <1h after "start" has a wrong start time
# SQL: market m counts (game winner: always; spreads/totals: line_liquidity.ok)
LINE_OK_SQL = ("(m.market_type = 'moneyline' OR m.condition_id IN "
               "(SELECT condition_id FROM line_liquidity WHERE ok = 1))")
RANK_ON = ("moneyline", "spreads", "totals", "any")   # expert rankings per bet type; 'any' = all types combined

# Rate limiting: published limits are 300 req/10s for /v2/trades, 500/10s for /events.
# We run at ~1/3 of the tighter one.
MAX_REQ_PER_SEC = 20.0   # docs: /v2/trades allows 300 req / 10 s; stay at 2/3 of that
FETCH_WORKERS = 16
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
TRACK_TZ = "America/New_York"  # what "today" means for the tracker; user is on Eastern time (2026-12-14)
MAX_PRICE_AGE_SEC = 6 * 3600      # skip pick if no aggressor trade on our side in last 6h
MAX_PRICE_AGE_SEC_LINES = 15 * 60 # spreads/totals are thinner: an hours-old price is not a price you could get
EXTRA_SLIPPAGE = 0.0              # added on top of the observed taker price (sensitivity knob)


def price_age(mtype):
    return MAX_PRICE_AGE_SEC if mtype == "moneyline" else MAX_PRICE_AGE_SEC_LINES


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
