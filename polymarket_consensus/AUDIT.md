INDEPENDENT AUDIT (2026-12-14)
Reviewer: a separate agent that did not write the code. It read all modules and tests, and probed
behaviour read-only on a 3-month snapshot of real data.

BOTTOM LINE: No look-ahead leak found in the core signal, ranking or pricing logic. The main risks
were the process around the holdout, liquidity assumptions, and the paper tracker. Fees were mostly
over-charged, which makes results look worse, not better.

FINDINGS -> WHAT WAS DONE

1. MEDIUM-HIGH: holdout games were already seen. A pipeline smoke test (1-month lookback) was run on
   Sep-Dec 2026 data, and its "holdout" weeks (Nov 29 - Dec 14) overlap the real holdout.
   -> NOT FIXABLE with this data (nothing exists after Dec 14). Disclosed here, in DECISIONS.md and in
      the report. Every change made after the smoke test came from this audit or was cosmetic; none
      came from smoke results. The truly untouched test is paper tracking from Dec 15, 2026 onward.

2. MEDIUM: the holdout step recomputed split boundaries instead of reusing the grid's.
   -> FIXED. `select` saves the exact market ids of each split. `holdout` refuses to run if they
      differ. The grid also refuses to run once the holdout exists.

3. MEDIUM: entry prices come from small trades (median $10); price impact of a $100 bet is ignored.
   -> MITIGATED. The final choice is re-run paying an extra 1c and 2c per share, shown in the report.

4. LOW-MEDIUM: experts' own taker fills could set our entry price, against the hard rule.
   -> FIXED. Taker rows matching any candidate expert's fill (same market, second, outcome, side,
      price, size) are removed before pricing. A test checks this.

5. MEDIUM (made results worse): the dated fee table disagreed with each market's own fee schedule.
   Examples: college basketball Feb-Mar 2026 was 1.75%, and some Aug-Nov 2026 markets were fee-free.
   -> FIXED. Each market's own Gamma feeSchedule/feesEnabled is used, with the dated table only as a
      fallback. Tests added.

6. MEDIUM (tracker): games pulled while live were never re-pulled after close, so later expert
   rankings would use incomplete positions.
   -> FIXED. A market is re-pulled once if its last pull was before it closed.

7. LOW-MEDIUM: weak stability filter. Neighbouring settings that make identical bets counted as
   independent support, and median-of-3 lets a spike through.
   -> FIXED. Only neighbours with a different set of bets count, at least 2 are required, and the
      score is the MEAN of the combo and those neighbours.

8. LOW: the chosen combo's validation ROI is biased upward (best of 10).
   -> FIXED in the report: validation is labelled "used for selection". Only holdout/paper are unbiased.

9. LOW: the holdout lock is advisory (--force-rerun, PMC_OUT, deleting the file).
   -> PARTLY FIXED. The grid and select now also refuse after holdout. The holdout run time and the
      chosen settings are logged in DECISIONS.md. A determined user can still bypass it; it guards
      against accidents, not intent.

10. LOW: an expert's "opened" time could reset at a month start, making an old position look fresh.
   -> FIXED. "Opened" is now when the wallet's current net side was actually opened, a raw position
      fact independent of pool or ranking. Test added (Nov 25 position, Dec 1 game, W=24h -> not counted).

11. LOW: D=1 minute can't be matched by a 15-minute tracker schedule.
   -> NOTED. The README says to schedule the tracker at least as often as D. The tracker logs detection
      and entry times so the lag is visible. The auditor measured no price drift between D=1 and D=60.

12. LOW: the bootstrap CI is likely too narrow, with few day-clusters in a short holdout.
   -> NOTED. The report shows the number of distinct days next to each CI. Read narrow-looking
      intervals on short periods with caution.

CHECKED AND FOUND OK (by the auditor)
- gameStartTime is reliable. Pre-start prices show no in-game information; big moves happen after the
  listed start, not before.
- Trades at/after start are excluded. Entry must be before start. Price lookup is "at or before entry".
- Ranking uses only markets resolved and started before the month, and only trades up to close.
- Pools and median bets come from the month containing the decision. No future data in the wallet universe.
- Dropping unresolved markets is harmless (none closed without a payout). 50/50 voids pay 0.5.
- The grid only simulates train + validation. Split boundaries use market counts only, no outcomes.
- Opposite-side taker conversion (sell other side at q = pay 1-q) is right. Median price age 96s.
- Position/cost-basis math, split equivalence and flips are correct. The fast and slow fire logic agree.
- The fee formula matches Gamma (exponent 1). Stake, fee, ROI, drawdown and bootstrap code are correct.
