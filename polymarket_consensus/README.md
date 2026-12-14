# Polymarket "consensus of experts" backtest

Read-only research. It never places orders and never asks for or stores wallet keys.

**The idea:** follow the best Polymarket traders and bet only when enough of them (K) are on the same side of a
game and few (≤ M) are on the other side. This project measures whether that would have made money, without
hindsight, and then paper-tracks it.

Scope: game-winner markets for NBA, college basketball, NFL and college football. All settings are in
`pmc/config.py`. Every modelling choice and the reason for it is in `DECISIONS.md`.

## Setup

Python 3.10+ with `requests numpy pandas pytest`. Run every command from this folder (`polymarket_consensus/`).

```bash
pip install -r requirements.txt
```

Network access to `gamma-api.polymarket.com`, `data-api.polymarket.com` and `clob.polymarket.com` is needed.
All data is cached in `data/pmc.sqlite` (several GB for 18 months; not committed to git).

## Steps

| # | Command | What it does | Time (approx.) |
|---|---|---|---|
| 0 | `python -m pytest -q tests` | Leak tests for the time-filtering logic | seconds |
| 1 | `python -m pmc.fetch markets --start 2025-06-01 --end 2026-12-14` | List resolved game markets (Gamma API) | ~2 min |
| 2 | `python -m pmc.fetch trades --start 2025-06-01 --end 2026-12-14` | Every trade of those markets (Data API v2). **Resumable**: re-run after a crash and it continues | 1–3 h |
| 3 | `python -m pmc.experts build` | Score wallets month by month using only the past; remove bots; save the top lists | minutes |
| 4 | `python -m pmc.backtest grid` | Simulate every setting combination on the **train + validation** periods | ~10–60 min |
| 5 | `python -m pmc.backtest select` | Shortlist stable settings on train, choose one on validation | seconds |
| 6 | `python -m pmc.backtest holdout` | Run the final choice and baselines **once** on the untouched holdout. Refuses to run twice | minutes |
| 7 | `python -m pmc.report` | Writes `reports/report.html` | seconds |

Add `--refresh` to a fetch command to re-download instead of using the cache. Use `--leagues nba nfl` to
restrict leagues. To study another category (e.g. politics), add its Gamma series ids to `LEAGUES` in
`pmc/config.py` and adjust `MARKET_TYPES`.

## Paper tracking (after you approve a final combo)

```bash
python -m pmc.tracker approve    # freezes the selected settings into data/approved_combo.json
python -m pmc.tracker today      # today's games + how many top bettors are on each side right now
python -m pmc.tracker run        # schedule this every few minutes on game days: logs picks
python -m pmc.tracker summary    # weekly: reports/paper_summary.md (live results vs. backtest)
python -m pmc.tracker dashboard  # rebuild the picks page from saved data (no API calls)
```

**Your picks page: `reports/picks.html`.** Open it in a browser and leave it open; it reloads every 5 minutes.
It shows today's picks as cards ("TAKE Warriors at 44¢ · $100 wins +$121"), games that are close to a pick
("heating up"), and a scoreboard: record, paper profit, streaks, levels (Tryouts → Rookie at 10 picks →
Starter 25 → All-Star 50 → MVP 100 → Hall of Fame 200) and badges. The "proof meter" counts toward ~200
settled picks, roughly what it takes to tell a real edge from luck.

**How often:** every 5 minutes on game days, from ~3 hours before the first game until the last one starts
(most picks fire 1–3 hours before tip-off). This must run on a computer that stays on, with the data folder.

Example cron entry (every 5 min from 9am to 11pm, plus a Monday summary):

```
*/5 9-23 * * * cd /path/to/polymarket_consensus && python -m pmc.tracker run >> data/tracker.log 2>&1
0 9 * * 1    cd /path/to/polymarket_consensus && python -m pmc.tracker summary
```

Each run refreshes markets, pulls new trades, rebuilds the expert pool with the same monthly rolling rule
when a new month starts, and flags picks only on games that start **today** (`TRACK_TZ` in `pmc/config.py`,
default Pacific time). Picks are logged to the SQLite
table `paper_picks` and `data/paper_picks.csv` (time, market, side, entry price, experts agreeing/opposing),
with results filled in when games resolve. Live entry price = the best ask in the public order book at the
time of the run, so the schedule adds up to its interval of delay (the chosen rule uses D = 1 minute,
so run it every few minutes).

## How the backtest avoids fooling itself

* **Experts from the past only**: each month's expert list uses only games that had finished before that
  month began. The wallet universe is everyone who traded these markets, not today's leaderboard.
* **Signals from the past only**: a pick uses only trades visible at that moment and must be entered before
  the game starts. The entry price is what other takers actually paid after our delay D, never the experts'
  own fills. Fees are charged by the date of the bet.
* **Time split**: train (first 60%), validation (20%), holdout (last 20%). The holdout is run once.
* **Stability**: a setting counts only if its neighbouring settings also work.
* **Honesty**: number of combinations tested, bootstrap confidence intervals, and simple baselines
  (favourite, random side, copy the #1 expert).

## Files

```
pmc/config.py     all settings
pmc/fetch.py      API pulls -> SQLite (resumable, rate-limited)
pmc/core.py       time-safe building blocks (positions, signal sweep, prices, fees) - unit-tested
pmc/experts.py    monthly walk-forward ranking + bot filter
pmc/backtest.py   grid / select / holdout
pmc/report.py     HTML report
pmc/tracker.py    paper tracker
pmc/dashboard.py  picks page (reports/picks.html): today's picks + scoreboard
tests/            leak tests + dashboard helpers
DECISIONS.md      dated decisions with reasons
AUDIT.md          independent review findings
```
