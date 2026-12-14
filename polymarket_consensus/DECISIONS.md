# Decisions log

Newest last. Each entry: date — decision — reason.

## 2026-12-14 — setup

- **Scope: basketball + American football only** (NBA, college basketball, NFL, college football). — User request. WNBA excluded unless asked.
- **Game-winner (moneyline) markets only.** — Spreads/totals/props are 10–30× more markets (checked: e.g. NBA Sep–Dec 2026 had 433 moneyline vs ~26k points-prop markets). Keeps the first study clean; `MARKET_TYPES` in `config.py` makes it a setting.
- **Project lives in `polymarket_consensus/` inside the MayorsofVegas repo.** — Repo is otherwise a website; a self-contained folder avoids touching it.
- **Network: added docs.polymarket.com, gamma-api, data-api, clob hosts to the environment allowlist.** — All four were blocked; user approved.

## 2026-12-14 — data sources (verified against docs.polymarket.com today)

- **Markets: Gamma `GET /events/keyset?series_id=…`** (cursor pagination, 100/page). — Tag filters on `/markets` returned nothing for college basketball; per-league *series* ids work. Old seasons use separate series (`nfl-2025`=10187, `cfb-2025`=10210, `nba`=2), discovered from events' `series` field.
- **Trades: Data API v2 `GET /v2/trades?condition=…`** with `taker_only=false` (every fill, both maker and taker rows → full positions) **and** `taker_only=true` (aggressor rows only → realistic prices). — v1 is retired (Nov 2, 2026) and v1 capped paging at offset 10,000; v2 uses cursors with no cap. Page size 1,000.
- **Prices: taken from trades, NOT `/v2/prices-history`.** — Docs: 1-minute history is kept only ~7 days, 5-minute ~60 days, 30-minute ~90 days; only 3h/12h bars are permanent. That cannot support entry delays of 1/15/60 minutes over 18 months. Trades are exact and permanent.
- **Outcome / times from Gamma market fields:** `gameStartTime` (scheduled start, known in advance), `closedTime` (resolution), `outcomePrices` (final 1/0, or 0.5/0.5 for a void).
- **Rate limits (docs):** `/v2/trades` 300 req/10s, `/events` 500 req/10s. We run ≤10 req/s total with 4 workers, honoring 429 `Retry-After`.
- **No historical order book exists in the API** → we never assume a spread; see entry price below.

## 2026-12-14 — modelling rules (fixed before any results were seen)

- **Net position**: every fill becomes "side-0 exposure" (buy outcome 0 or sell outcome 1 = +; reverse = −). Selling shares you never bought (from a split) is economically buying the other side at 1−price, so this is exact. Size of a position = cost basis in USD of the current net side.
- **Wallet P&L** = sells − buys + final shares × payout, using only fills with time ≤ the market's close. Same split/merge equivalence makes this exact for binary markets (fees ignored for ranking).
- **ROI** = P&L ÷ USD spent on buys (needs ≥ $500 bought). **Edge** ("profit vs entry price") = average over markets of (payout of the wallet's net side − its average entry price).
- **Ranking cut-off**: pool for month m uses only markets that *resolved* before the first instant of m (and started before it). The pool used for a decision at time t is the pool of the month containing t.
- **"Median bet"** = median over the lookback markets of USD bought in that market.
- **Meaningful position** = cost basis ≥ Y × median bet. **Opened time** = when it became meaningful (tracked even before the wallet entered the pool, so a wallet joining the pool on the 1st doesn't look "freshly opened").
- **Window W** applies to *agreeing* experts. **Opposing** experts count if they hold a meaningful opposite position regardless of when opened (stricter = safer).
- **One decision per market**: the first moment the rule is met before start. If that pick is later blocked (price band, no price, game started before entry) there is no retry.
- **Entry**: time = signal time + D. Must be before the game's scheduled start, else no pick. Price = the last price a *taker actually paid* for our side at or before entry time (taker BUY of our side at p, or taker SELL of the other side at q = 1−q). Must be ≤ 6h old, else no pick. Experts' own fills are never used as our price. Paying the taker price already includes the spread.
- **Fees** (taker formula from docs: shares × rate × p × (1−p)), by date from the changelog: 0 before 2026-02-18; college basketball 0.03 from 2026-02-18 (rate not stated in the changelog — assumption); all sports 0.03 from 2026-03-30; 0.05 from 2026-07-10. Taker rebates ignored (conservative).
- **Stake** $100 flat (incl. fee), settle at resolution payout.
- **Bot / market-maker filter** (per lookback window, thresholds fixed a priori): bought both outcomes in ≥ 50% of markets; or ≥ 50 trade rows per market on average or ≥ 5,000 in the window; or |P&L| / volume < 0.5% with ≥ $50k volume and ≥ 500 trades. Counts logged in table `bot_log` and the report.
- **Splits**: backtest markets (after warm-up) sorted by game start; first 60% train, next 20% validation, last 20% holdout. Warm-up = first full month + max lookback (6 months), so X=3 and X=6 are tested on the same markets.
- **Selection rule**: combos with ≥ 100 train picks; smoothed score = median train ROI of the combo and its one-step neighbours (K, M, Y, W, D, pool size) that have ≥ 30 picks; need ≥ 2 such neighbours. Shortlist top 10, choose the highest validation ROI with ≥ 30 validation picks. Holdout run once; the script refuses to re-run or re-select afterwards.
- **Confidence intervals**: bootstrap 2,000×, resampling whole days (picks on the same day aren't independent).
- **Baselines** on the same markets and entry times: favourite, random side (exact expectation = average of both sides), and copying the single top-ranked expert (K=1, no opposition rule, same Y/W/D/band).
