# Polymarket "consensus of experts" backtest

Read-only research. It never places orders and never asks for or stores wallet keys.

**The idea:** follow the best Polymarket traders and bet only when enough of them (K) are on the same side of a
game and few (≤ M) are on the other side. This project measures whether that would have made money, without
hindsight, and then paper-tracks it.

Scope: game-winner, point-spread and over/under markets for NBA, college basketball, NFL and college football
(each bet type is backtested separately: add `--type spreads` or `--type totals` to the backtest and report steps).
A spread or over/under line only counts once $2,000 has been traded on it **before the game**, and only from that
moment on, so the choice of lines never uses what happened later (`pmc/lines.py`). All settings are in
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

## Paper tracking (after you approve a rule)

```bash
python -m pmc.tracker approve [--type spreads] [--verdict "No proven edge yet"]   # freeze a backtested rule
python -m pmc.tracker snapshot    # monthly, on the machine with the full database: refresh the expert lists
python -m pmc.tracker run         # flag picks on today's games, settle finished ones, rebuild the picks page
python -m pmc.tracker today       # same, printed, nothing logged
python -m pmc.tracker summary     # weekly: reports/paper_summary.md (live results vs. backtest)
python -m pmc.tracker dashboard   # rebuild the picks page from saved picks (no API calls)
```

**Where it lives:** everything `run` needs is in `tracker_state/` (committed): approved rules
(`approved_<type>.json`), this month's expert lists (`experts.json`) and every paper pick (`paper_picks.csv`).
So `run` works on any machine with this repo, starting from an empty database: it pulls only today's games
(about 10 seconds to a minute).

**Your phone page:** a private claude.ai page, "Sharp Consensus picks", republished by an hourly scheduled task
(10:07 AM to 11:07 PM Eastern) that runs `tracker run` in a fresh cloud session, commits `paper_picks.csv` and
publishes `reports/picks.html`. It shows today's picks as cards ("TAKE Knicks −4.5 at 52¢ · $100 wins +$89"),
games close to a pick ("heating up"), a scorecard per bet type, and a game-style scoreboard: record, paper profit,
streaks, levels (Tryouts → Rookie 10 → Starter 25 → All-Star 50 → MVP 100 → Hall of Fame 200 picks) and
badges. The proof meter counts toward ~200 settled picks per bet type, roughly what it takes to tell a real edge
from luck.

**How often:** hourly by default. The rules were tested entering 1–60 minutes after the signal, so checking
more often (e.g. every 5–15 minutes from 3 hours before the first game) is closer to the backtest. To run it
yourself as well: `python -m pmc.tracker run` from this folder (it uses its own scratch database, `data/live.sqlite`), then commit
`tracker_state/paper_picks.csv` so the hourly job sees your picks.

**Experimental tracks:** `tracker_state/experiments.json` lists extra rules (e.g. "7 of the top 200 sharps agree")
that are paper-tracked with their own picks and record, shown in a separate section of the page. A track with `"list": "combo"` is
"your rule": it reads two other tracks' lists (named in `legs`) per game. Only one list qualifies → take it; both
on the same side → fade; opposite sides → no pick. It locks at the last hourly check before tip-off. `tracker today
--date YYYY-MM-DD` previews a later day without logging anything. `python -m pmc.backfill YYYY-MM-DD` adds a past day's
picks that the hourly check missed (priced at the last trade, shown as "added after the game").

**Rules of the game:** only games starting **today** in Eastern time; one pick per game per bet type; a pick
locks in when it fires (later moves by top bettors are shown, not acted on); for spreads/totals, a line whose price
is outside the allowed range is skipped and the next line of that game to fire can still be picked; entry price = the best ask in the
public order book at the time of the run; settled from Polymarket's final result. Each month, run
`tracker snapshot` with the full database and commit `tracker_state/experts.json`; until then the page warns
that last month's expert list is in use.

## Leaderboard tracker (separate page)

```bash
python -m pmc.leaderboard run        # hourly: read the top 50 of Polymarket's Sports leaderboard, flag picks, settle
python -m pmc.leaderboard today      # preview, logs nothing
python -m pmc.leaderboard dashboard  # rebuild reports/leaderboard.html from saved picks
```

A pick when 7+ of the top 50 (30-day profit) are on one side and at most 2 on the other. Own picks file
(`tracker_state/leaderboard_picks.csv`) and page; runs hourly from its own scheduled task. Details in DECISIONS.md
(2026-12-16).

## Sharps tracker (separate page)

```bash
python -m pmc.sharps run      # one check: flag picks, settle, save, rebuild reports/sharps.html
python -m pmc.sharps watch    # extra checks every 10 min while a game starts within 75 min (ends within 45 min)
python -m pmc.sharps replay 2026-12-15   # add past days, marked and not counted in the record
```

Game winners, spreads and over/unders are tracked separately: own list of 200 sharps, own picks, own record. 7+ agree,
at most 1 against. Commit `tracker_state/sharps_picks.csv` and `tracker_state/sharps_checks.csv` (a log of every check
and its vote counts) after each run. The lists come from `tracker snapshot` and need refreshing every month.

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
pmc/tracker.py    paper tracker (tracker_state/ holds its saved state)
pmc/dashboard.py  picks page (reports/picks.html): today's picks + scoreboard
pmc/leaderboard.py  top-50 Sports leaderboard tracker + its page (reports/leaderboard.html)
tests/            leak tests + dashboard helpers
DECISIONS.md      dated decisions with reasons
AUDIT.md          independent review findings
```
