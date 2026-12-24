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

## 2026-12-14 — build notes

- **Pilot pull done**: 4,205 markets, 7.0M fills, 2.4M taker rows, 0 failures, ~20 min with 8 workers. The pull was limited by workers rather than the rate limit, so workers went from 4 to 8, still ≤10 req/s.
- **Full history = Jun 2025 → Dec 14 2026 (18 months)**: 13,634 resolved markets. Football 2025 seasons are in separate series (`nfl-2025`, `cfb-2025`); without them the 2025 NFL/CFB seasons were silently missing. Lesson: count markets per league per month after every scan.
- **Backtest period** (6-month warm-up from the first full month, Jul 2025) = Jan 2026 → Dec 2026, ~9,250 markets. College basketball is ~55% of them. Off-season months (May–Aug) have few games, so the 60/20/20 split by *market count* gives roughly: train Jan → early Oct 2026, validation → late Nov, holdout = last ~3–4 weeks. The holdout is therefore one slice of one season, which limits what it can prove; per-league results are shown for that reason.
- **Smoke test** on a pilot snapshot with a 1-month lookback (`PMC_DB`/`PMC_OUT` env vars redirect the DB and outputs, so a test can never use up the real holdout lock). Whole pipeline ran (grid 35k combos in 38s). Its numbers are meaningless and are not reported.
- **Shortlist de-duplication**: settings that produce exactly the same train bets (e.g. a price band that never binds, M=1 vs M=2 when no one opposes) are collapsed to one, so the shortlist holds 10 *different* strategies. This changes nothing about which bets any combo makes.

## 2026-12-14 — changes from the independent audit (made BEFORE the real grid run; see AUDIT.md)

- **Holdout contamination disclosed.** The smoke test's "holdout" (Nov 29–Dec 14, 1-month lookback) overlaps the real holdout. I looked at those numbers. No rule was changed because of them; the changes below come from the audit. Paper tracking from Dec 15 is the clean test.
- **Fees: use each market's own Gamma `feeSchedule`/`feesEnabled`** (historical per market, e.g. CBB Feb–Mar 2026 = 1.75%, some fall-2026 markets fee-free). The dated table is now only a fallback. — It matched the data better than my reading of the changelog.
- **Experts' own fills removed from entry prices** (match on market, second, outcome, side, price, size against every candidate expert's fills). — The user's hard rule. The audit measured the old bias as ~0, but the rule should hold by construction.
- **"Opened" = when the wallet opened its current net side**, not when it became "meaningful". — Avoids an old position looking fresh at a month start (audit #10), and matches the user's wording "opened within W".
- **Stability rule tightened**: only neighbours making *different* bets count, need ≥ 2, score = mean (was median). — Identical-bet neighbours aren't independent support (audit #7).
- **Frozen splits**: `select` stores the market ids per split; `holdout` refuses if they changed; `grid`/`select` refuse after holdout. — Audit #2/#9.
- **Price-impact sensitivity**: the final choice is also reported paying +1¢ and +2¢ per share. — Audit #3: the median trade setting our price is ~$10.
- **Tracker re-pulls games after close** if they were pulled while live. — Audit #6.
- **"Edge" ranking now also needs ≥ $500 bought in the lookback** (as ROI already did). — The smoke expert list showed $1–$5 bettors topping the edge ranking; ratio scores on tiny capital are noise. Based on what the list looked like, not on any performance numbers.
- **Fetcher memory leak fixed** (the 18-month pull was OOM-killed at 14 GB after ~6,800 feeds): finished downloads were kept alive by the futures dict. No data lost; the pull resumed from the saved per-market state.

## 2026-12-14 — real run (logged BEFORE the holdout was run)

- Grid: 69,984 combos on train (Dec 1 2025 → Sep 12 2026) + validation (→ Nov 14 2026); holdout = Nov 14 → Dec 14 2026. 10,742 backtest markets.
- Grid-wide: median train ROI −1.1% (40% of eligible combos positive); median validation ROI −6.5% (19% positive); train-vs-validation ROI correlation 0.08.
- Chosen by the pre-set rule: **6-month lookback, ROI score, top 200 overall, Y=0.5, W=any, K=5, M=1, D=1 min, price band 0.10–0.90**. Train 114 picks ROI +23.3%; validation 31 picks ROI +23.4%.
- final_choice.json sha256 prefix: d12916553f242ac6. Holdout run follows, once.
- **Holdout result (run once, 2026-12-14):** 30 picks, win rate 53.3% vs 43.8% implied, ROI **+17.5%**, 95% CI −29% to +62% (19 days) → *includes zero*. With +2¢ extra cost: +12.2%. Same games: favourite −17.4%, random side −1.1%. Verdict by the pre-set rule: **no proven edge**. Supporting but not conclusive: "won − implied" at K=5 was +9.0 / +10.9 / +9.6 points in train / validation / holdout, and ROI rose from K=2 (negative) to K=5–6 in all three periods. ~75% of picks are NBA. Next step: paper tracking (Dec 15 onward is truly untouched).

## 2026-12-14 — "today's games only" (user request)

- **User clarified**: follow bettors on day-to-day *games*, not futures; only suggest bets on games happening today. — Experts were already ranked only on single-game moneyline markets (no futures/props in the data). Checked the backtest: 173 of the final rule's 175 picks were entered within 24h of the game (median 1.6h before start); the 2 earlier ones both lost. So the backtest already reflects "today's games"; it was not re-run (re-running after seeing the holdout would be tuning on it).
- **Tracker now only considers games starting today** in `TRACK_TZ` (assumed America/Los_Angeles, editable), and has a `today` view showing how many top bettors are on each side of each game. Schedule `run` every ~5 min (rule's D = 1 min).

## 2026-12-14 — rule approved for paper tracking (user: "let's try this for now")

- Approved: top 200 by ROI (6-month lookback), Y=0.5, any open time, K=5, M=1, D=1 min, price 10–90¢. Frozen in `data/approved_combo.json`.
- Check schedule: every 5 min on game days, from ~3h before the first game until the last starts. Reason: 79% of backtest picks fired within 6h of start (median 1.6h); D=1 min means a slow schedule adds delay.

## 2026-12-14 — picks page with a game-style scoreboard (user request)

- `reports/picks.html`, rebuilt on every `tracker run`: today's pick cards, "heating up" games (2+ of the 5 needed, clearly labelled not-picks), record/profit/streak tiles, levels by settled picks, badges, profit chart. — User asked for a simple, clear, fun view.
- Levels and the "proof meter" are tied to settled-pick counts, not profit; the meter target is ~200 picks (at the backtest's ~+17% ROI and ~1.1 per-bet volatility, about where the edge is ~2 standard errors from zero). — Keeps the game honest: you level up by collecting evidence, not by a lucky week.
- Skipped signals (price out of range, no seller, game started) are shown but don't count toward the record. Live outputs (`picks.html`, `today.csv`, `paper_summary.md`) are gitignored: they change every run.

## 2026-12-14 — checked other market types (no change made)

- Polymarket game markets, Sep 15–Dec 14 2026, by reported trading volume: game winner $1,499M; spreads $665M; totals (O/U) $364M; player props ~$13M total (NBA ~$7.5M, NFL ~$5M; none for college hoops). Quarter/half markets are small.
- Spreads/totals come as many lines per game (NBA ≈ 29 spread lines per game). Tracker stays game-winner only until the user decides.

## 2026-12-14 — what if the other side piles in after a pick? (user question)

- **Rule unchanged: a pick locks in when it fires**, same as the backtest (you'd already hold the bet).
- Backtest check of the 175 picks, counts re-measured at game start: 27 (15%) no longer qualified by then, almost all because ≥2 top bettors had moved to the other side. Only 3 ended with MORE on the other side (all 3 won). Train+validation: those 21 picks did *better* (ROI +52.5% vs +18.3%). Holdout: 6 picks, 1 won (−64.7%). Small and contradictory → no evidence for a cancel/exit rule; using the holdout to add one would be tuning on it.
- **Now tracked live** (`agree_now`, `oppose_now` in `paper_picks`, refreshed every run until the game starts) and shown as a ⚠ note on the pick card. Pre-registered check: after 50 settled paper picks, compare picks where opposition grew past 1 vs. the rest; consider an exit rule only if a fresh, separate test supports it.

## 2026-12-14 — Eastern time, phone page, hourly cloud run, spreads & over/unders (user request)

- **All times Eastern** (`TRACK_TZ = America/New_York`): "today" = games starting before midnight ET.
- **Phone page = private claude.ai artifact**, republished by an hourly scheduled task (10:07 AM–11:07 PM ET).
  User accepted hourly for now. Note: the backtest entered 1–60 min after a signal, so hourly checks can get
  different prices or miss games that start before the next check. Live results measure "hourly checks".
- **The tracker no longer needs the 21 GB database to run.** Everything it needs is in `tracker_state/`
  (committed): approved rules, the month's expert lists (`experts.json`, ~45 KB) and every paper pick
  (`paper_picks.csv`, the source of truth). Each hourly run starts from an empty database and pulls only today's
  games. Reason: cloud sessions are temporary.
- **Monthly expert refresh still needs the full database** (`tracker snapshot`). Until it is re-run in a new
  month, the page shows a warning and picks are tagged with the month of the expert list they used.
- **Spreads & over/unders added** to the pipeline: download lines with ≥ $2,000 traded (99% of the money),
  experts ranked separately per bet type (plus a test of rankings on all bet types combined), one pick per game
  per bet type (first line to qualify), its own 60/20/20 split and one-time holdout per bet type. The same
  minimum is applied in the ranking table and the backtest, so lines the tracker pulls live but that end up
  tiny can't leak into rankings.
- **Download rate raised to 20 requests/s** (docs: /v2/trades allows 300 per 10 s). Reason: the 96k-feed pull
  would otherwise take ~3.5 h.
- 2026-12-14: user asked for **no notifications**. Hourly task recreated with notifications off; the first one (with push on) is paused.

## 2026-12-14 — audit caught a hindsight leak in spreads/totals; fixed before any results were seen

- **Leak:** spread/total lines were chosen by Polymarket's *final* volume, which includes trading during the game.
  A line that got busy because of what happened in the game could get into the test. The independent audit
  flagged it; the spreads search was stopped and the totals search never started. **No spreads/totals results
  were produced or looked at.**
- **New rule (rankings, backtest and tracker alike):** a line counts only once **$2,000 has been traded on it
  before the game** (aggressor price × size), and only **from that moment on** (`t_liq`, `pmc/lines.py`): a signal
  that was already there fires at `t_liq`, never earlier. Reason: uses only what was known at the time.
  The old $2,000 final-volume filter now only describes what was downloaded; checked on 1,500 lines that final
  volume ≥ pre-game trading (1 exception), so nothing that passes the new rule is missing.
- **Spread/total entry price must be ≤ 15 min old** (was 6 h, still 6 h for game winner). Reason: thin lines; an
  hours-old price is not one you could get.
- **Data checks:** lines with no line value, or closed < 1 h after their listed start (wrong start time, so
  "pre-game" trades may be in-game), are left out. Game winner has 26 such markets; left in, to keep the locked,
  already-tested game-winner backtest unchanged (disclosed in the audit).
- **Tracker:** a game is locked only by a real pick; a line skipped for price is logged once and other lines of that
  game can still be picked (same as the backtest). Default database is now `data/live.sqlite`, never the research
  database. The monthly snapshot re-downloads markets fetched before they closed. Spread signs come from the
  question text (Gamma's `line` sign is flipped on 2,072 older lines).
- Fees on Sep–Oct 2026 lines checked: genuine `zero_fees` markets, not missing data.
- 10 new tests cover these (`tests/test_lines.py`).

## 2026-12-14 — spreads: final choice (logged BEFORE the one-time holdout run)

- 139,968 setting combinations tested on 9,964 spread lines (Dec 2025 – Dec 14 2026); 11,497 had ≥100 training picks.
- Chosen by the pre-set rule (stable shortlist on train → best validation ROI with ≥30 picks):
  top 25 bettors by profit on ALL bet types over the last 3 months, positions ≥ 1× their median bet opened within
  24 h, K=2 agree, M ≤ 2 against, enter 15 min after the signal, no price band.
  Train: 110 picks, ROI +11.8% (95% range −6% to +28%). Validation: 34 picks, ROI +5.0% (−22% to +45%).
- Already visible: every shortlisted combo's training range includes zero, and validation is tiny. Expect "no
  proven edge". The holdout is run once now, whatever it shows.
- **Spreads holdout (run once, 2026-12-14): 14 picks, 7 won, ROI −4.7% (95% range −67% to +48%).** Below the
  30-pick minimum for a holdout, so it can't confirm anything. Baselines at the same times: favourite −14.6%,
  random side −4.1%. **Verdict: no proven edge.** Not re-tuned.

## 2026-12-14 — second audit findings handled; over/under final choice (logged BEFORE its holdout)

- Second independent audit (after the spreads holdout, before the over/under selection): **no look-ahead leak.**
  - Entry price may come from the last trade *before* the signal (by up to 15 min for lines, 6 h for game
    winner), i.e. before the experts' own buying moved the price: optimistic. **Handled as a check, not a re-tune:**
    `backtest price_check` re-runs each LOCKED final rule requiring a trade at or after the signal, and the report
    shows both. Reason: the spreads and game-winner holdouts were already used, so changing their rule now would be
    tuning after seeing results.
  - The "closed < 1 h after start" check now uses the GAME's result time (game-winner market), not the line's own:
    an Over can resolve early. Re-checked: 0 of 48,202 lines change status, so nothing needed re-running.
  - Tracker vs backtest entry prices differ (best ask at the hourly run vs. last trade ≤ 15 min old): disclosed;
    live results measure "hourly checks at the best ask".
- **Over/under:** 139,968 combinations on 10,329 lines; 8,257 had ≥100 training picks. Chosen by the pre-set rule:
  top 200 bettors by ROI over the last 3 months (over/under only), positions ≥ 0.5× median bet opened within 1 h of
  the game, K=3 agree, M ≤ 1 against, enter 1 min after the signal, no price band.
  Train: 108 picks, ROI +32.5% (95% range +17% to +48%). Validation: 87 picks, ROI +21.4% (+5% to +38%).
  Caution: with 140k combinations tested, strong training numbers are expected by luck alone; validation was used
  for choosing, so it is biased upward. Only the holdout (run once now) and paper tracking are fair tests.
- **Over/under holdout (run once, 2026-12-14): 49 picks, 41% won at ~51¢ average, ROI −23.1% (95% range −49% to
  +3%).** Baselines at the same times: favourite −2.1%, random side −4.6%. The strong training/validation numbers did
  not hold up: classic overfitting from testing 140k combinations. **Verdict: failed its final test.** Not re-tuned.
- **Stricter price check (entry from a trade at or after the signal)**, same locked rules:
  game winner holdout 20 picks +24.9% (default 30, +17.5%); spreads unchanged (its 15-min wait makes the two rules
  identical); over/under holdout 39 picks −3.4% (default 49, −23.1%). No verdict changes.
- `price_check` uses the exact games and split saved with each choice (5 game-winner games finished after that search
  and would otherwise shift the split boundaries).

## 2026-12-14 — do "top bettors" keep winning the next month? (user question, analysis only)

- Top 200 each month (same ranking as each chosen rule, past months only), their OWN results on bets that settled the
  following month, Dec 2025 – Nov 2026: game winner **+4.0%** (9 of 11 months positive); spreads **−1.3%** (4 of 11);
  over/under **−0.2%** (5 of 11). Partial Dec 2026 left out.
- Reading: past "top" status barely carries over for spreads/totals (close to a coin flip), a little for game
  winner. Copying adds cost (later, worse prices), so the backtest results are what you'd expect. No rule changed.

## 2026-12-14 — three new tests (user request), pass/fail bars set BEFORE any result

Caveat up front: the last ~20% of games (each bet type's holdout) were already seen for one rule per type. These
tests are new, mechanical procedures fixed below before running; the paper tracker (games nobody has seen) stays
the final judge.

1. **Monthly re-pick** (does the best combination change, and can you catch it in time?). At the start of each month,
   among the ~140k combinations of the original search, take the one with the highest ROI over the previous 3 months
   (min 30 picks, only games already settled before the month started) and bet it for that month. Score every month
   chained together. Secondary (reported, not used to decide): 6-month window. One pick per game per bet type.
   **Pass:** ≥ 100 picks, ROI > 0 and the 95% range (day-clustered bootstrap) above zero.
2. **"Sharps" by price, not profit (closing-line value).** For each wallet: how much better their pre-game entry price
   was than the last pre-game price (cents per $ staked, net position per game, ≥ 20 games in the window, same bot
   filter). Each month, top 200 by this score over the previous 3 months (games started before the month).
   **Gate:** their own results the next month must beat the profit-ranked top 200 (game winner +4.0%, spreads −1.3%,
   over/under −0.2%) and be positive in ≥ 7 of 11 months. Only if a bet type passes the gate, build picks from them
   (same agreement rules), and judge those picks with test 1's bar.
3. **Cost of following late.** For each chosen rule (and a broad K=2, M=0, top-200 signal for more data): average
   price at the signal vs. our entry price after 1, 5, 15, 30, 60 min, and ROI by delay. Measurement only, no pass/fail.

## 2026-12-15 — results of the three tests

**Test 1, monthly re-pick: FAIL for all three bet types.** (3-month window is the pass/fail; 6-month shown.)
- Game winner: 270 picks, −5.8% (95% range −17% to +6%); 6-month: 96 picks, +7.6% (−10% to +25%).
- Spreads: 153 picks, −15.9% (−31% to −1%, reliably losing); 6-month: 111 picks, −12.1%.
- Over/under: 58 picks (< 100), +2.3% (−22% to +27%); 6-month: 95 picks, −5.9%.
- Every month the past-3-month winner showed +30% to +77%; the next month it was usually negative. The "best
  combination right now" is mostly luck and does not carry over.

**Test 2, top 200 by price quality (CLV), their own results the next month** (gate: beat the profit-ranked top 200
and be positive in ≥ 7 of 11 months):
- Game winner −1.6% (7 of 11) vs profit-ranked +4.0% → FAIL.
- Spreads +3.6% (6 of 11) vs −1.3% → FAIL (months).
- Over/under +3.5% (7 of 11) vs −0.2% → **PASS.** Their price quality also carried over (positive next-month CLV
  in 9 of 11 months). As pre-registered, over/under picks were then built from these bettors (next entry).

**Test 3, cost of following late:** the price barely moves after a signal (≤ 0.3¢ on average, either direction,
up to 60 min). So the experts' edge is not mainly "getting in first"; following later costs little. Fewer picks
qualify with longer waits (lines get thin or the game starts).
- **Over/under picks from the CLV-ranked top 200 (pre-registered follow-up), monthly re-pick, 3-month window:
  123 picks, ROI +11.6% (95% range −6% to +30%) → FAIL** (range includes zero), though the best result of any
  test so far. 6-month window: 76 picks, −3.9%. Not the pass/fail, for reference: the old over/under rule's settings
  with CLV-ranked bettors gave train +7.6% (125), validation +25.0% (97), holdout −16.1% (86).
- Takeaway: price-quality ("sharp") bettors in over/unders show lasting skill, but their agreement picks don't yet
  clear the bar. No rule added to the tracker.

## 2026-12-15 — how many must agree? K up to 20 (user question, exploratory)

- The searches tested K = 2..10 agreeing (of top 25/50/100/200). Added a scan to K = 15, 20 for one fixed setting
  (top 200 by 6-month ROI, any open time, 15-min wait), all games incl. already-seen holdout weeks (`pmc/kscan.py`).
- 15–20 of the top 200 on one side almost never happens: 0 game-winner picks in a year; 0–5 over/under; 14–36 spread.
- Pattern: more agreement helps game winners up to ~5 (K=5, M≤1: 157 picks, +19.1%, range +1% to +37%) and
  over/unders up to ~10 (K=10, M≤2: 40 picks, +28.6%, range +6% to +51%); nothing works for spreads.
- Caution: 84 cells were looked at, so ~4 would show a range above zero by luck alone; samples are small. Exploratory
  only, no rule changed. The current game-winner paper rule (top 200, K=5, M≤1) already sits on the best cell.

## 2026-12-15 — 7 agreeing, sharps only (user question, exploratory; `pmc/sharps_k.py`)

"Sharps" = top 100/200 by price quality (CLV, last 3 months); compared with top by profit / ROI (last 3 months),
same settings (≥ 0.5× usual bet, any open time, 15-min wait), all games including already-seen holdout weeks.
- **Game winner, 7 agree, ≤ 1 against: sharps top 200 → 365 picks, +15.9% (range −0% to +34%)** vs profit-ranked
  +4.0% (243). By period: train +20% (247), validation −8% (90), holdout +55% (28): not steady. At 5 agree, sharps
  also beat profit-ranked in every cell (e.g. top 100, ≤ 0 against: +17.0% vs −0.7%).
- Over/under, 7 agree: sharps +2.7% (244) vs profit +4.6% (216): no gain. Spreads: negative either way.
- Many cells were looked at today, so no result here counts as proof. Best lead: game-winner sharps. Not added to the
  tracker without the user's OK.

## 2026-12-15 — six experimental paper tracks (user request)

- Added to the tracker, kept apart from the main rules (own picks and record; `track` column in paper_picks.csv;
  config in `tracker_state/experiments.json`): for game winner, spread and over/under, two lists of top 200 bettors
  (last 3 months, refreshed monthly by `tracker snapshot`): **Sharps** (price quality / CLV) and **Highest return**
  (ROI). Rule: 7+ agree, at most 1 against, position ≥ 0.5× their usual bet, enter 15 min after the signal, no price
  band, one pick per game per track. Reason: the user wants to test these ideas live; paper tracking is the only test
  on games nobody has seen.
- Backtest numbers shown on the page are exploratory (all games, incl. already-seen holdout weeks, many settings
  tried): sharps game winner +15.9% (365 picks); return game winner −10.4% (83); sharps spread −4.0% (241); return
  spread −16.2% (166); sharps O/U +2.7% (244); return O/U +6.7% (181).
- First run (Dec 14, 8:20 PM ET): no picks. Closest: game winner Knicks, 7 sharps on it but 4 against (blocked).

## 2026-12-15 — tracker bug lost live picks on Dec 14; fixed

- The picks page crashed whenever today had a pick (`t_detected` not loaded), so the hourly runs at ~7:12 and
  ~8:12 PM ET saved nothing. Main-rule signals that fired: Warriors (6:48 PM, game 8:00) — **missed**, not
  backfilled (no live price was recorded); Hawks (6:54 PM, game 9:00) — **logged by a manual run at 8:26 PM at 49¢**;
  Raptors (6:58 PM, game 7:00) and Over 212.5 Nets–Pistons (6:20 PM, game 7:00) fired too close to the start for an
  hourly check to catch anyway. Fixed, with a regression test that builds the page with real picks.
- Experimental tracks started ~8:20 PM; earlier signals today (sharps Grizzlies, sharps Steelers, sharps Over 211.5
  Nets–Pistons, return Warriors, return Under 212.5 Wizards–Celtics, return Under 38.5 Steelers–Jaguars) were before
  they existed and are not counted.

## 2026-12-15 — sharps vs highest-return on the same game (user question, exploratory; `pmc/headtohead.py`)

Past games Dec 2025 – Dec 2026, top 200 of each list (last 3 months), ≤ 1 against, 15-min wait.
- Splits (opposite sides) are rare: 7+ agree → game winner 1, spreads 5, totals 9; 5+ agree → 33 / 28 / 36.
- When they split, the **highest-return side usually won**: game winner (5+) 28 of 33 (85%, avg price 69¢, ROI
  +22.9%; sharps' side 15% at 31¢, ROI −49%); totals (5+) 58% vs 39%; totals (7+) 7 of 9. Spreads mixed. On splits the
  sharps mostly took the underdog.
- When both lists agreed, the shared side did NOT do well: game winner ROI −18% (5+, 101 games), −25% (7+, 18).
- Small samples and many comparisons; leads only. No rule changed.

## 2026-12-15 — Fade check (bet against both lists when they agree on a game winner)
- Ran `python -m pmc.fade`. Both lists (sharps + highest return, top 200) on the same side, 5+ each: 100 games. Betting with them: −16.5%. Betting against them: +18.6%, but the range runs from −6% to +39%, so it includes zero.
- The gain comes almost all from one period: train −1%, valid +39%, holdout −21% (6 games). At 7+ each: 18 games, +5.6%.
- Decision: no fade rule. We found this pattern after slicing the data many ways, so it's a lead, not an edge. It can only become a paper track if the user asks.
- 2026-12-15: user asked to add the fade track to the page. Added it as a paper-only experimental track called
  `fade_moneyline`. When the sharps list and the highest-return list (top 200, 3 months) each have 5+ on the same
  game winner, with at most 1 against in each, it bets the other team. Entry is 15 min after the later of the two
  signals, at the live best ask. It uses those two lists, so it needs both of their tracks in experiments.json.
  Its backtest numbers are rounded from pmc/fade.py. The real test is new games.
- 2026-12-15: the user set their own rule, to track whatever the results ("my own test"). It replaces the 5+ fade
  track. Track ids are `mine_<type>`, for game winner, spread and over/under. A list is "on" a side at 7+ agreeing
  with at most 1 against (the sharps list and the highest-return list, each top 200).
  - Only one list on → take that side. Both on the same side → fade (the other side). Opposite sides → no pick,
    logged as `skipped_split`.
  - The two lists are compared per game, not per line. The same team, Over or Under on different lines still
    counts as the same side. A fade goes on the line of the list that qualified second.
  - Why it locks at the last hourly check ≤65 min before tip-off: the second list can qualify hours after the
    first, and a fade or split can only be judged once both have had their chance. The cost: a list that
    qualifies after the lock is missed. Example: Dec 14, the Return list hit 7 on the Warriors at 7:29, after the
    7:07 lock, so the replay took the Grizzlies when the game was really a split.
  - New `why` column in paper_picks: sharps / return / fade / split.
- 2026-12-15: the user asked for the page to include all picks and records. Added `python -m pmc.backfill <date>`:
  it adds a past day's picks for every rule (main, single lists, your rule) that the hourly check missed.
  Dec 14 got 13 picks: 3 main, 6 single-list and 4 your-rule.
  Each added pick is priced at the last trade at the moment it would have been taken, marked
  `price_source=backfill_last_trade`, and shown as "(added after the game)". These picks count in the
  records, because the user wants the full picture.
- 2026-12-15: the user wants the page to show only their experiment. `dashboard.build` now renders
  `build_mine` whenever a `combo` track exists. The page shows your rule's record, profit, streak, today's picks
  and "would pick" previews, a watch list, a scorecard by bet type and by reason, badges, a chart and results.
  The main rules and single-list tracks still log to paper_picks.csv in the background: it costs nothing, and the
  lists feed your rule. They're just not shown.

## 2026-12-16 — Leaderboard tracker: top 50 on Polymarket's Sports leaderboard, 7 agree / at most 2 against (user request)

- **Separate tracker** (`pmc/leaderboard.py`): own picks file `tracker_state/leaderboard_picks.csv`, own page
  `reports/leaderboard.html`, own hourly job and private page. Reason: adds nothing to the working "My Rule" tracker's
  run or page, so it can't break it. It reuses the tracker's game download, vote counting, pick logging and settlement.
- **List** = `GET data-api /v2/leaderboard?category=sports&time_period=month`, top 50 by profit, re-read every run.
  Assumption: the 30-day board (the API also has day / week / all-time). One setting, `PERIOD`.
- **Rule**: 7+ on one side, at most 2 on the other; game winner, spread, over/under; NBA, CBB, NFL, CFB; games today
  (Eastern); one pick per game per bet type; locks when it fires (no fade/lock-at-tip-off logic); entry at the live
  best ask on the first check after it fires; no price band; $100 paper.
- **What counts as a vote**: a position of at least 0.5× the bettor's usual bet (same as the other tracks), where usual bet =
  median USD bought per market over their last 1,000 fills, **and at least $100**. Reason: 12 of today's top 50 had
  usual bets of $12–$45 (high-frequency bots); without a floor their leftover inventory of a few dollars would count
  for or against a side. The floor did not change today's two picks (checked before logging).
- **No backtest**: today's leaderboard already contains the people who won past games, so testing old games
  against it would be hindsight. Historical leaderboards aren't available from the API. Paper tracking is the test.
- First live run 2026-12-16 6:27 PM ET: Raptors to win vs Spurs at 48¢ (7 for, 2 against); Under 213.5 Suns–Pistons
  at 49¢ (7 for, 1 against).

## 2026-12-19 — Leaderboard tracker: major leagues added; past days replayed (user request)

- **Leagues**: the leaderboard tracker now scans `C.ALL_LEAGUES` = the original four + `C.EXTRA_LEAGUES` (NHL, MLB,
  WNBA, MLS, Premier League, La Liga, Bundesliga, Serie A, Ligue 1, Champions League, ATP, WTA, UFC). User chose
  "major leagues" over all ~497 Polymarket leagues to keep hourly runs fast (~30 s). The main tracker, backtest and
  expert lists still use `C.LEAGUES` only: their rules were tested on those four.
- **Soccer game winners** are three Yes/No markets per game. Sides read "Liverpool FC to win" / "… not to win",
  "Draw" / "No draw"; game name comes from a sibling market (`tracker.yes_no_labels`, `event_game`).
- **Hourly schedule**: from Dec 20 the job runs 6:09 AM–11:09 PM ET (was 10:09 AM) so early European kickoffs (7:30 AM ET) can be picked (user request). Replays of earlier days keep the 10 AM start.
- **Replay** (`python -m pmc.leaderboard backfill <dates>`): Dec 17–19 had no live picks logged. Replayed with
  today's top 50; entry = last trade at the first hourly run (:10, 10 AM–11 PM ET) after the signal, on the game's
  day, before tip-off. Marked `price_source=replay_last_trade` and shown in their own section, **not counted in the
  record** (user choice): today's 30-day list already favors people who won those games (hindsight).
  Result: 8 picks, 4–4, −$29. Three Dec 19 games still in play were left out; re-run the replay for 2026-12-19
  after they settle to add them.

## 2026-12-24 — Sharps tracker with separate records per bet type (user request)

- **Why:** the top-50 leaderboard rule rarely fires (3 live picks since Dec 16), and 30-day profit is a weak sign of
  skill. The user asked for the sharps rule as the main page, with spreads and over/unders too, each tracked separately.
- **Rule unchanged** from the Dec 15 sharps tracks (experiments.json): top 200 by CLV per bet type, 7+ agree, at most 1
  against, 15-min wait, no price band. New code is `pmc/sharps.py`; records are never added up across bet types.
- **Records start at 0-0 on Dec 24.** Replay of Dec 15-23 with the list fixed on Dec 1-14 (so no hindsight in the list):
  11 picks at hourly checks. Game winner 4-1 (+$663, of which one 17c underdog is +$465), spread 2-0 (+$247),
  over/under 2-2 (-$60). Shown apart, not counted. Too few to mean anything.
- **Extra checks:** in that week 14 signals fired; hourly checks catch 11 and 10-min checks 13 (the 2 extra both lost).
  `watch` adds 10-min checks before games.
- **Check log** (`sharps_checks.csv`): every check and its vote counts, so a missed pick can be explained.
- **Known gap:** the "My Rule" job has saved no picks since Dec 15 although its sharps tracks should have fired. Cause
  not established.
