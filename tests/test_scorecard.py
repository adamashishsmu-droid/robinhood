import datetime as dt

import pandas as pd

import scanner
import scorecard

CFG = scanner.load_cfg()
CT = scanner.CT


def bars(rows, start, freq):
    idx = pd.date_range(start, periods=len(rows), freq=freq, tz=CT)
    return pd.DataFrame([{"open": c, "high": h, "low": l, "close": c} for h, l, c in rows], index=idx)


def test_replay_target_stop_and_same_bar_counts_as_stop():
    b = bars([(101, 99.5, 100.5), (103, 100, 102.5)], "2026-12-22 09:00", "5min")
    assert scorecard.replay(100, 99, 102, b) == ("target", 102, 2.0)
    b = bars([(100.5, 98.9, 99)], "2026-12-22 09:00", "5min")
    assert scorecard.replay(100, 99, 102, b) == ("stop", 99, -1.0)
    b = bars([(102.5, 98.5, 100)], "2026-12-22 09:00", "5min")       # both touched
    assert scorecard.replay(100, 99, 102, b)[0] == "stop"


def test_scalp_exits_at_flat_time():
    # verdict 13:50, price drifts, never hits stop/target -> out at the 2:20 bar close
    rows = [(100.4, 99.8, 100.1)] * 12
    b = bars(rows, "2026-12-22 13:55", "5min")
    v = {"time": "2026-12-22T13:50:00-06:00", "ticker": "X", "lane": "scalp", "verdict": "NO", "score": 8,
         "ticket": None, "verifier": {"entry": 100.1, "stop": 99.6, "target": 101.0}}
    r = scorecard.evaluate(v, CFG, fetch=lambda t, i, p: b)
    assert r["outcome"] == "time" and r["target"] == 101.3              # scalp target is always +1.2%
    assert r["r"] == 0.0 and r["method"] == scorecard.METHOD            # in and out at 100.1
    v["verifier"].update(entry=99.7, stop=99.0)                         # price never came back to 99.7
    r = scorecard.evaluate(v, CFG, fetch=lambda t, i, p: b)
    assert r["outcome"] == "no fill" and r["r"] is None
    assert scorecard.summary({"a": r})["NO"]["n"] == 0


def test_swing_time_stop_and_open():
    daily = bars([(112, 110, 111)] * 20, "2026-12-23", "B")
    v = {"time": "2026-12-22T11:52:00-06:00", "ticker": "UPS", "lane": "pullback", "verdict": "GO", "score": 8,
         "ticket": {"entry": 111.47, "stop": 106.33, "target": 121.30}, "verifier": {}}
    r = scorecard.evaluate(v, CFG, fetch=lambda t, i, p: daily)
    assert r["outcome"] == "time" and r["exit"] == 111                  # 15th trading day close
    r = scorecard.evaluate(v, CFG, fetch=lambda t, i, p: daily.iloc[:5])
    assert r["outcome"] == "open"


def test_summary_and_update(tmp_path):
    import json
    vp = tmp_path / "v.jsonl"
    vp.write_text(json.dumps({"time": "2026-12-22T09:00:00-06:00", "ticker": "A", "lane": "pullback", "verdict": "NO",
                              "score": 7, "ticket": None, "verifier": {"entry": 10, "stop": 9, "target": 12}}) + "\n")
    daily = bars([(10.2, 8.8, 9)], "2026-12-23", "B")
    res = scorecard.update(CFG, fetch=lambda t, i, p: daily, path=tmp_path / "s.json", verdicts_path=vp)
    s = scorecard.summary(res)
    assert s["NO"]["stop"] == 1 and s["NO"]["avg_r"] == -1.0 and s["GO"]["n"] == 0
    assert "NO calls, if taken anyway: 1 finished" in scorecard.text(s)
