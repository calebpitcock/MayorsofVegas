"""Tests for the parts most likely to leak future information."""
import random
from datetime import datetime, timezone

import pytest

from pmc.core import (NetPosition, aggressor_series, bet_pnl, counts_at, eligible_for_ranking,
                      fee_rate_at, fire_table, market_fee_rate, first_fire, pool_month_for, price_at,
                      ranking_window, side0_delta, sweep_market)
from pmc.timeutil import add_months, month_start


def ts(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())


NOV = ts("2026-11-01")
DEC = ts("2026-12-01")
START = ts("2026-12-10T00:00:00")


# ------------------------------------------------------------ ranking windows

def test_ranking_window_ends_at_month_start():
    lo, hi = ranking_window(DEC, 3, add_months)
    assert hi == DEC and lo == ts("2026-09-01")


def test_market_resolving_after_cutoff_is_excluded():
    lo, hi = ranking_window(DEC, 3, add_months)
    assert eligible_for_ranking(DEC - 1, DEC - 3600 * 5, lo, hi)
    assert not eligible_for_ranking(DEC, DEC - 3600, lo, hi)          # resolved exactly at cutoff
    assert not eligible_for_ranking(DEC + 60, DEC - 3600, lo, hi)     # game before, resolution after
    assert not eligible_for_ranking(None, DEC - 3600, lo, hi)         # unresolved


def test_pool_month_is_month_of_decision_time():
    assert pool_month_for(DEC - 1) == NOV
    assert pool_month_for(DEC) == DEC


# ------------------------------------------------------------ positions

def test_side0_delta_and_split_equivalence():
    assert side0_delta(0, "BUY", 0.6, 10) == (10, 0.6)
    assert side0_delta(1, "SELL", 0.4, 10) == (10, 0.6)     # selling outcome 1 == buying outcome 0
    d, p0 = side0_delta(1, "BUY", 0.3, 5)
    assert d == -5 and abs(p0 - 0.7) < 1e-12


def test_net_position_cost_basis_and_flip():
    p = NetPosition()
    p.apply(100, 0.5)            # long side 0, $50
    assert p.side == 0 and abs(p.C - 50) < 1e-9
    p.apply(-40, 0.6)            # reduce 40%
    assert abs(p.E - 60) < 1e-9 and abs(p.C - 30) < 1e-9
    p.apply(-100, 0.6)           # flip: now short 40 side-0 == long 40 side 1 at 0.4
    assert p.side == 1 and abs(p.E + 40) < 1e-9 and abs(p.C - 16) < 1e-9
    p.apply(40, 0.5)
    assert p.side is None and p.C == 0


# ------------------------------------------------------------ signal sweep

def make_world():
    pools = {DEC: {"a", "b", "c", "x"}}
    med = {DEC: {"a": 10, "b": 10, "c": 10, "x": 10, "outsider": 10}}
    return pools, med


def test_future_trades_are_never_used():
    pools, med = make_world()
    evs = [(START - 7200, "a", 100, 0.5), (START - 3600, "b", 100, 0.5),
           (START + 60, "c", 100, 0.5),       # after start -> must be ignored
           (START + 600, "x", -100, 0.5)]
    s = sweep_market(evs, START, pools, med, (1.0,))[1.0]
    assert all(t < START for t, _ in s)
    assert first_fire(s, START, None, 3, 0) is None              # c's trade is in the future
    f = first_fire(s, START, None, 2, 0)
    assert f == (START - 3600, 0, 2, 0)                          # fires at the 2nd expert's trade


def test_fire_time_uses_only_fills_visible_at_that_time():
    pools, med = make_world()
    evs = [(START - 9000, "a", 100, 0.5), (START - 8000, "x", -100, 0.5),
           (START - 5000, "b", 100, 0.5), (START - 100, "c", 100, 0.5)]
    s = sweep_market(evs, START, pools, med, (1.0,))[1.0]
    # with M=0 the opposing expert x blocks the signal for the whole time
    assert first_fire(s, START, None, 2, 0) is None
    assert first_fire(s, START, None, 2, 1) == (START - 5000, 0, 2, 1)
    assert first_fire(s, START, None, 3, 1) == (START - 100, 0, 3, 1)


def test_opposing_expert_who_exits_stops_blocking():
    pools, med = make_world()
    evs = [(START - 9000, "x", -100, 0.5), (START - 8000, "a", 100, 0.5),
           (START - 7000, "b", 100, 0.5), (START - 6000, "x", 100, 0.5)]   # x closes out
    s = sweep_market(evs, START, pools, med, (1.0,))[1.0]
    assert first_fire(s, START, None, 2, 0) == (START - 6000, 0, 2, 0)


def test_window_W_counts_position_open_time_not_pool_join_time():
    # 'a' opens in November (not in pool), joins pool at Dec 1. With W=6h, a's position
    # was opened weeks before start, so it must NOT count as opened within the window.
    pools = {NOV: {"b"}, DEC: {"a", "b"}}
    med = {NOV: {"a": 10, "b": 10}, DEC: {"a": 10, "b": 10}}
    evs = [(ts("2026-11-20"), "a", 100, 0.5), (START - 3600, "b", 100, 0.5)]
    s = sweep_market(evs, START, pools, med, (1.0,), boundaries=[DEC])[1.0]
    assert first_fire(s, START, 6 * 3600, 2, 0) is None
    assert first_fire(s, START, None, 2, 0) == (START - 3600, 0, 2, 0)


def test_pool_membership_follows_decision_month():
    # 'a' is only in the November pool; a December decision must not count it.
    pools = {NOV: {"a", "b"}, DEC: {"b", "c"}}
    med = {NOV: {"a": 10, "b": 10, "c": 10}, DEC: {"a": 10, "b": 10, "c": 10}}
    evs = [(ts("2026-11-28"), "a", 100, 0.5), (ts("2026-12-05"), "b", 100, 0.5)]
    s = sweep_market(evs, START, pools, med, (1.0,), boundaries=[DEC])[1.0]
    assert first_fire(s, START, None, 2, 0) is None


def test_size_threshold_Y():
    pools, med = make_world()
    evs = [(START - 5000, "a", 30, 0.5), (START - 4000, "b", 100, 0.5)]   # a has $15 at risk
    s = sweep_market(evs, START, pools, med, (1.0, 2.0))
    assert first_fire(s[1.0], START, None, 2, 0) == (START - 4000, 0, 2, 0)   # 15 >= 1*10
    assert first_fire(s[2.0], START, None, 2, 0) is None                       # 15 < 2*10


def test_non_pool_wallets_ignored():
    pools, med = make_world()
    evs = [(START - 5000, "a", 100, 0.5), (START - 4000, "outsider", 100, 0.5)]
    s = sweep_market(evs, START, pools, med, (1.0,))[1.0]
    assert first_fire(s, START, None, 2, 0) is None


def test_fire_table_matches_first_fire_randomized():
    rng = random.Random(1)
    wallets = list("abcdefghij")
    pools = {DEC: set(wallets[:8])}
    med = {DEC: {w: 10 for w in wallets}}
    for trial in range(200):
        evs = sorted((START - rng.randint(1, 50) * 600, rng.choice(wallets),
                      rng.choice([-1, 1]) * rng.choice([5, 30, 100]), rng.uniform(0.2, 0.8))
                     for _ in range(rng.randint(1, 25)))
        s = sweep_market(evs, START, pools, med, (1.0,))[1.0]
        for w in (None, 3600 * 3):
            ft = fire_table(s, START, w, range(1, 6), (0, 1, 2))
            for k in range(1, 6):
                for m in (0, 1, 2):
                    assert ft.get((k, m)) == first_fire(s, START, w, k, m)


# ------------------------------------------------------------ entry price & fees

def test_entry_price_uses_last_aggressor_trade_at_or_before_tau():
    agg = aggressor_series([(0, "BUY", 0.40, 100), (1, "SELL", 0.55, 200),   # == buy side0 @0.45
                            (0, "BUY", 0.90, 300)])                         # future relative to tau
    assert price_at(agg[0], 250, 10_000) == pytest.approx(0.45)
    assert price_at(agg[0], 99, 10_000) is None
    assert price_at(agg[0], 300, 10_000) == pytest.approx(0.90)            # inclusive at tau
    assert price_at(agg[0], 250, 10) is None                               # stale price -> no pick


def test_fee_schedule_by_date():
    from pmc.config import FEE_SCHEDULE
    assert fee_rate_at(ts("2026-01-01"), "nba", FEE_SCHEDULE) == 0
    assert fee_rate_at(ts("2026-02-20"), "cbb", FEE_SCHEDULE) == 0.03
    assert fee_rate_at(ts("2026-02-20"), "nba", FEE_SCHEDULE) == 0
    assert fee_rate_at(ts("2026-05-01"), "nfl", FEE_SCHEDULE) == 0.03
    assert fee_rate_at(ts("2026-12-01"), "nfl", FEE_SCHEDULE) == 0.05


def test_bet_pnl():
    assert bet_pnl(0.5, 1.0, 0.0) == pytest.approx(100.0)
    assert bet_pnl(0.5, 0.0, 0.05) == pytest.approx(-100.0)
    # fee makes a win smaller: cost/share = 0.5 + 0.05*0.25
    assert bet_pnl(0.5, 1.0, 0.05) == pytest.approx(100 / 0.5125 - 100)


def test_open_time_survives_month_start_even_if_unranked_before():
    # 'a' opens Nov 25 while UNRANKED (no median bet in Nov), becomes ranked + pooled Dec 1.
    # For a Dec 1 20:00 game with W=24h, a's position is weeks old and must not count.
    start = ts("2026-12-01T20:00:00")
    pools = {NOV: {"b"}, DEC: {"a", "b"}}
    med = {NOV: {"b": 10}, DEC: {"a": 10, "b": 10}}
    evs = [(ts("2026-11-25"), "a", 100, 0.5), (start - 3600, "b", 100, 0.5)]
    s = sweep_market(evs, start, pools, med, (1.0,), boundaries=[DEC])[1.0]
    assert first_fire(s, start, 24 * 3600, 2, 0) is None
    assert first_fire(s, start, None, 2, 0) == (start - 3600, 0, 2, 0)


def test_open_time_resets_on_flip_and_close():
    p = NetPosition()
    p.apply(10, 0.5, 100)
    p.apply(5, 0.5, 200)          # adding keeps the original open time
    assert p.opened_at == 100
    p.apply(-30, 0.5, 300)        # flip -> new side opened at 300
    assert p.side == 1 and p.opened_at == 300
    p.apply(15, 0.5, 400)         # flat
    assert p.side is None and p.opened_at is None


def test_market_fee_rate_prefers_market_schedule():
    from pmc.config import FEE_SCHEDULE
    t = ts("2026-12-01")
    assert market_fee_rate(0, None, t, "nba", FEE_SCHEDULE) == 0.0         # market had fees off
    assert market_fee_rate(1, 0.0175, t, "cbb", FEE_SCHEDULE) == 0.0175
    assert market_fee_rate(None, None, t, "nba", FEE_SCHEDULE) == 0.05      # unknown -> dated fallback
