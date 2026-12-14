from pmc.dashboard import level_for, result_of, streaks


def test_result_of():
    assert result_of({"payout": 1.0}) == "W"
    assert result_of({"payout": 0.0}) == "L"
    assert result_of({"payout": 0.5}) == "P"
    assert result_of({"payout": None}) is None


def test_streaks():
    assert streaks([]) == (0, 0)
    assert streaks(["W", "W", "L", "W", "W", "W"]) == (3, 3)
    assert streaks(["W", "L", "L"]) == (-2, 1)
    assert streaks(["W", "W", "P", "W"]) == (3, 3)     # a push (50-50 refund) neither breaks nor ends a run


def test_levels():
    assert level_for(0)[0][1] == "Tryouts" and level_for(0)[1][0] == 10
    assert level_for(25)[0][1] == "Starter"
    assert level_for(250)[0][1] == "Hall of Fame" and level_for(250)[1] is None
