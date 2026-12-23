import datetime as dt
import json
import tomllib

import numpy as np
import pandas as pd
import pytest

import research_store as store
import rules
import scalp_backtest as sb
import scanner

CT = scanner.CT
CFG = tomllib.loads((scanner.HERE / "config.toml").read_text())
AFTER_CLOSE = dt.datetime(2026, 12, 22, 15, 10, tzinfo=CT)


def day_bars(day="2026-12-22", n=78, price=100.0):
    idx = pd.date_range(f"{day} 08:30", periods=n, freq="5min", tz=CT)
    return pd.DataFrame(dict(open=price, high=price + 1, low=price - 1, close=price, volume=1000.0), index=idx)


def test_finished_days_are_saved_once_and_never_changed(tmp_path):
    first = store.save_bars(CFG, AFTER_CLOSE, lambda ts: {"TQQQ": day_bars()}, tmp_path)
    assert (first["days"], first["added"]) == (1, 78) and "SOXL" in first["missing"]
    before = (tmp_path / "2026-12-22.csv.gz").read_bytes()
    # Yahoo later reports other prices: the saved bars stay, and the difference is counted
    again = store.save_bars(CFG, AFTER_CLOSE, lambda ts: {"TQQQ": day_bars(price=50)}, tmp_path)
    assert again["differ"] == 78 and again["added"] == 0
    assert (tmp_path / "2026-12-22.csv.gz").read_bytes() == before
    # a ticker that was missing the first time is filled in
    third = store.save_bars(CFG, AFTER_CLOSE, lambda ts: {"TQQQ": day_bars(), "SOXL": day_bars()}, tmp_path)
    assert third["added"] == 78 and third["differ"] == 0
    bars, files = store.load_bars(tmp_path)
    assert len(files) == 1 and sorted(bars) == ["SOXL", "TQQQ"]
    pd.testing.assert_frame_equal(bars["TQQQ"], day_bars(), check_freq=False, check_names=False)


def test_unfinished_day_is_not_saved(tmp_path):
    fetch = lambda ts: {"TQQQ": pd.concat([day_bars("2026-12-21"), day_bars(n=20)])}
    store.save_bars(CFG, dt.datetime(2026, 12, 22, 14, 55, tzinfo=CT), fetch, tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["2026-12-21.csv.gz"]
    # half day: closed at 12:00, so 12:10 is late enough
    store.save_bars(CFG, dt.datetime(2026, 12, 24, 12, 10, tzinfo=CT), lambda ts: {"TQQQ": day_bars("2026-12-24", 42)}, tmp_path)
    assert (tmp_path / "2026-12-24.csv.gz").exists()


def test_no_data_writes_nothing(tmp_path):
    assert store.save_bars(CFG, AFTER_CLOSE, lambda ts: {}, tmp_path)["days"] == 0
    assert list(tmp_path.iterdir()) == []


def test_each_run_gets_its_own_file(tmp_path):
    now = dt.datetime(2026, 12, 23, 18, 0)
    p = store.save_run("scalp", {"n": 1}, {"since": dt.date(2026, 12, 23)}, "abc", tmp_path, now)
    saved = json.loads(p.read_text())
    assert saved["result"] == {"n": 1} and saved["data_fingerprint"] == "abc" and "commit" in saved
    with pytest.raises(FileExistsError):
        store.save_run("scalp", {}, {}, "abc", tmp_path, now)


def test_fingerprint_follows_content(tmp_path):
    f = tmp_path / "a.csv.gz"
    f.write_bytes(b"1")
    one = store.fingerprint([f])
    assert one == store.fingerprint([f])
    f.write_bytes(b"2")
    assert store.fingerprint([f]) != one


def future(rows, start="2026-12-22 10:00"):
    idx = pd.date_range(start, periods=len(rows), freq="5min", tz=CT)
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def test_play_fills_and_exits():
    assert sb.play(future([(101, 102, 100.5, 101)]), 100, 99, 102) is None              # never reached the entry
    assert sb.play(future([(100, 103, 98, 100)]), 100, 99, 102)[:2] == (-1.0, "stop")    # both hit: the stop
    assert sb.play(future([(100, 102.5, 99.5, 102)]), 100, 99, 102)[:2] == (2.0, "target")
    r, why, _ = sb.play(future([(100, 101, 99.5, 100), (98, 98.5, 97, 98)]), 100, 99, 102)
    assert (r, why) == (-2.0, "stop")                                                     # gapped under the stop
    r, why, at = sb.play(future([(100, 101, 99.5, 100.5)] * 4, "2026-12-22 14:15"), 100, 99, 102)
    assert (r, why, at.strftime("%H:%M")) == (0.5, "flat", "14:20")


def rec(ticker, hhmm, market="risk_on", score=9, exit_hhmm=None, ok=True):
    t = pd.Timestamp(f"2026-12-22 {hhmm}", tz=CT)
    return (ticker, t, market, score, ok, True, True, 50.0, 1.0, "target",
            pd.Timestamp(f"2026-12-22 {exit_hhmm or hhmm}", tz=CT))


def test_live_rule_set_follows_config_scores():
    live = sb.rule_sets(CFG)["live rules"]
    rows = pd.DataFrame([rec("TQQQ", "10:00", score=7), rec("TQQQ", "13:00", score=7), rec("NVDL", "10:00", score=8),
                         rec("SQQQ", "10:00"), rec("SQQQ", "10:30", "mixed"), rec("TQQQ", "10:30", ok=False)],
                        columns=sb.RECORD_COLS)
    assert [live(r) for r in rows.itertuples(index=False)] == [True, False, False, False, True, False]


def test_one_trade_at_a_time_and_costs():
    rows = pd.DataFrame([rec("TQQQ", "10:00", exit_hhmm="10:10"), rec("TQQQ", "10:10"), rec("TQQQ", "10:15")],
                        columns=sb.RECORD_COLS)
    trades = sb.pick(rows, lambda r: True)
    assert [t.time.strftime("%H:%M") for t in trades] == ["10:00", "10:15"]
    # 1 cent on a $50 stock with a 1% ($0.50) stop costs 0.02R
    s = sb.stats(trades, 1, {"TQQQ": 0.01}, draws=50)
    assert s["avg_r"] == pytest.approx(0.98)
    assert s["low"] is None and "too few days" in sb.text({"x": {"1c": s}})   # one day proves nothing


def test_baseline_keeps_bars_the_live_rules_block():
    """The market rule is a MUST in rules.py; records must still include bars that fail it."""
    rng = np.random.default_rng(1)
    idx = pd.DatetimeIndex([t for d in ("2026-12-18", "2026-12-21", "2026-12-22")
                            for t in pd.date_range(f"{d} 08:30", periods=78, freq="5min", tz=CT)])
    close = 50 + np.cumsum(rng.normal(0, 0.05, len(idx)))
    b = pd.DataFrame(dict(open=close, high=close + 0.1, low=close - 0.1, close=close, volume=1e5), index=idx)
    args = ("TQQQ", "bull", b)
    on = sb.ticker_records((*args, {t: "risk_on" for t in idx}, CFG))
    off = sb.ticker_records((*args, {t: "risk_off" for t in idx}, CFG))
    assert on and len(on) == len(off)
    assert all(a[3] - 1 == z[3] for a, z in zip(on, off))                # against the market: 1 point less
    assert rules.needed_score(on[0][1], CFG, ticker="TQQQ") in (7, 8)


def test_since_keeps_tickers_that_only_lost():
    win, loss = list(rec("TQQQ", "10:00")), list(rec("TQQQ", "10:00"))
    win[1] = win[10] = pd.Timestamp("2026-12-21 10:00", tz=CT)
    loss[8:10] = -1.0, "stop"
    rows = pd.DataFrame([win, loss], columns=sb.RECORD_COLS)
    s = sb.summarize(rows, CFG, since=dt.date(2026, 12, 22))["live rules"]["0c"]
    assert s["n"] == 1 and s["avg_r"] == -1.0
