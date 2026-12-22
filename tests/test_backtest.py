import pandas as pd

import backtest

P = {"time_stop_days": 15}


def frame(rows, base=100.0, n_warm=60):
    """n_warm flat-rising rows (keep price over the 50 SMA) then the given (o,h,l,c) rows."""
    warm = [(base - 10 + k * 0.1,) * 4 for k in range(n_warm)]
    data = warm + rows
    idx = pd.date_range("2025-01-01", periods=len(data), freq="B")
    return pd.DataFrame(data, columns=["open", "high", "low", "close"], index=idx).assign(volume=1e6)


T = {"entry": 100.0, "stop": 98.0, "target": 104.0}


def test_not_triggered():
    d = frame([(99, 99.5, 98.5, 99)] * 3)
    assert backtest.play(d, 59, T, P) is None


def test_stop_first_when_both_hit():
    d = frame([(99.5, 105, 97, 100)])
    r = backtest.play(d, 59, T, P)
    assert r["why"] == "stop" and r["exit"] == 98.0


def test_target_and_breakeven():
    d = frame([(99.5, 102.5, 99.5, 102), (102, 104.5, 101, 104)])
    assert backtest.play(d, 59, T, P)["why"] == "target"
    d = frame([(99.5, 102.5, 99.5, 102), (101, 101, 99.0, 99.5)])
    r = backtest.play(d, 59, T, P)
    assert r["why"] == "breakeven" and r["exit"] == 100.0
    r = backtest.play(d, 59, T, P, breakeven=False)
    assert r["why"] != "breakeven"


def test_gap_fill_price_and_summary():
    d = frame([(101, 101.8, 100.5, 101.5), (101, 101, 97, 97.5)])
    r = backtest.play(d, 59, T, P)
    assert r["fill"] == 101 and r["exit"] == 98.0
    s = backtest.summarize([dict(score=9, r=2.0, pnl=200, why="target"),
                            dict(score=8, r=-1.0, pnl=-100, why="stop"),
                            dict(score=7, r=-1.0, pnl=-100, why="stop"),
                            dict(score=9, r=0.5, pnl=50, why="open")])
    assert s["ticket"]["n"] == 2 and s["ticket"]["avg_r"] == 0.5 and s["open"] == 1
    assert s["below"]["n"] == 1
