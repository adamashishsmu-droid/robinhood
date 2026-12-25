"""Audit steps 9, 10 and the research half of 11: no permanent decision on incomplete prices, and a second backtest on
the scanner's own clock beside the registered one. Made-up bars only. Each test failed on 5babebb unless named a control."""
import copy
import datetime as dt
import json

import pandas as pd
import pytest

import research_store as store
import scalp_backtest as sb
import trial
import verify
from tests.test_live_grades import closed
from tests.test_research import CFG, CT, future, walk

D = lambda n, m=12, y=2026: dt.date(y, m, n)
at = lambda text: pd.Timestamp(text, tz=CT)
NAMES = store.tickers(CFG)


def full(days=("2026-12-22", "2026-12-23"), n=78):
    return {t: walk(list(days), n) for t in NAMES}


def missing(bars, a=22, b=23, **k):
    return store.missing(bars, CFG, D(a), D(b), **k)


# ---------- is the archive complete? ----------
def test_control_full_days_and_a_half_day_are_complete():
    assert missing(full()) == [] and missing(full(["2026-12-24"], 42), 24, 24) == []


def without(b, *slots):
    return b.drop([at(s) for s in slots])


@pytest.mark.parametrize("harm", [
    lambda b: b.iloc[:-19],                                       # 59 of 78 bars
    lambda b: without(b, "2026-12-23 14:20"),                     # the bar a scalp is sold on
    lambda b: without(b, "2026-12-23 11:00"),
    lambda b: pd.concat([b, b.iloc[-3:]]).sort_index(),           # the same bar twice
    lambda b: b.assign(high=b["high"].where(b.index != at("2026-12-23 11:00"), 1.0)),
    lambda b: b.assign(close=b["close"].where(b.index != at("2026-12-23 11:00"), float("inf")))])
@pytest.mark.parametrize("name", ["TQQQ", "SPY"])
def test_any_unexplained_hole_or_impossible_bar_is_noticed(name, harm):
    bars = full()
    bars[name] = harm(bars[name])
    assert missing(bars) == [f"2026-12-23: {name}"]


def reply(ticker, rows):
    """What Robinhood sends: a filler bar (interpolated) where nothing traded."""
    return json.dumps({"data": {"results": [dict(symbol=ticker, interval="5minute", bars=[
        dict(begins_at=at(t).tz_convert("UTC").isoformat(), open_price="5", high_price="5", low_price="5", close_price="5",
             volume=v, interpolated=v == 0) for t, v in rows])]}})


def test_a_slot_with_no_trades_is_told_apart_from_missing_data(tmp_path):
    bars = full()
    bars["TECS"] = without(bars["TECS"], "2026-12-23 10:00", "2026-12-23 11:00", "2026-12-23 12:00")
    asked = []

    def fetch(calls, cfg):
        asked.append(calls)
        return [reply("TECS", [("2026-12-23 10:00", 0), ("2026-12-23 11:00", 900)])]            # 12:00 isn't in the reply
    known = store.explain_gaps(bars, CFG, D(22), D(23), fetch, tmp_path)
    assert known == store.quiet_slots(tmp_path) == {"TECS": {at("2026-12-23 10:00")}}
    assert missing(bars, known=known) == ["2026-12-23: TECS"]
    bars["TECS"] = full()["TECS"].drop(at("2026-12-23 10:00"))
    assert missing(bars, known=known) == []
    store.explain_gaps(bars, CFG, D(22), D(23), fetch, tmp_path)
    assert len(asked) == 1 and all(c[1]["symbols"] == ["TECS"] for c in asked[0])               # nothing left to ask
    bars["TECS"] = bars["TECS"].iloc[:0]                                                        # a lost day is no quiet day
    assert "TECS" in missing(bars, known=known)[0]


def test_a_damaged_list_of_quiet_slots_explains_nothing(tmp_path):
    (tmp_path / "no_trades.json").write_text('{"TECS": "all of it"')
    with pytest.raises(ValueError):
        store.quiet_slots(tmp_path)


def test_the_archive_job_fails_when_today_did_not_arrive(monkeypatch, tmp_path):
    import scanner
    s = scanner.Scanner(CFG, done_path=tmp_path / "done.txt")
    now = dt.datetime(2026, 12, 23, 15, 15, tzinfo=CT)
    ok = dict(days=1, added=9, differ=0, missing=[])
    monkeypatch.setattr(store, "save_bars", lambda *a, **k: ok)
    monkeypatch.setattr(store, "explain_gaps", lambda *a, **k: {})
    monkeypatch.setattr(store, "load_bars", lambda *a: (full(["2026-12-21", "2026-12-22"]), []))      # 60 days, but not today
    with pytest.raises(RuntimeError, match="2026-12-23"):
        s.archive_job(now)
    monkeypatch.setattr(store, "load_bars", lambda *a: (full(["2026-12-21", "2026-12-22", "2026-12-23"]), []))
    s.archive_job(now)


# ---------- leaving a day out ----------
@pytest.fixture
def t(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ARCHIVE", tmp_path)
    monkeypatch.setattr(trial, "backtest", lambda *a: ({}, dict(avg_r=0.05, low=0.01, high=0.1), dict(low=0.01)))
    return dict(trial.terms(), backtest_from="2026-12-23", interim_review="2026-12-24", final_review="2026-12-28")


def decide(t, tmp_path, bars, day, skip=None, basis=None):
    return trial.reviews(day, t, bars, lambda skip: None, CFG, [], [], skip or {}, tmp_path / "d.json")


def test_only_a_day_with_a_real_hole_can_be_left_out(t, tmp_path):
    bars = {k: pd.concat([walk(["2026-12-21", "2026-12-22", "2026-12-23"]), walk(["2026-12-24"], 42), walk(["2026-12-28"])]) for k in NAMES}
    out, why = decide(t, tmp_path, bars, D(24), {D(23): "it was a bad day"})
    assert out == [] and "2026-12-23 is complete" in why and not (tmp_path / "d.json").exists()
    bars["TQQQ"] = without(bars["TQQQ"], "2026-12-23 11:00")
    assert "TQQQ" in decide(t, tmp_path, bars, D(24))[1]
    assert "say why" in decide(t, tmp_path, bars, D(24), {D(23): ""})[1]
    out, why = decide(t, tmp_path, bars, D(24), {D(23): "Yahoo and Robinhood both lost 11:00"})
    assert "Continue" in out[0] and why == ""
    out, why = decide(t, tmp_path, bars, D(28))                                                  # carried to the final review
    assert out and "PASS" in out[0], why
    kept = trial._decisions(t, tmp_path / "d.json")["final"]["basis"]
    assert kept["left_out"] == {"2026-12-23": "Yahoo and Robinhood both lost 11:00"}


def test_a_day_left_out_feeds_no_later_indicator():
    bars = full(["2026-12-21", "2026-12-22", "2026-12-23"])
    assert D(22) not in set(store.leave_out(bars, [D(22)])["TQQQ"].index.date) and D(22) in set(bars["TQQQ"].index.date)


def test_a_decision_says_what_it_was_based_on(t, tmp_path):
    bars = {k: pd.concat([walk(["2026-12-21", "2026-12-22", "2026-12-23"]), walk(["2026-12-24"], 42)]) for k in NAMES}
    decide(t, tmp_path, bars, D(24))
    b = trial._decisions(t, tmp_path / "d.json")["interim"]["basis"]
    assert b["trial"] == t["scalp_version"] and b["method"] == sb.METHOD and b["cost_cents"] == 1 and b["seed"] == 1
    assert b["through"] == "2026-12-24" and b["settings"]["scalp"] == CFG["scalp"] and b["settings"]["calendar"] == CFG["calendar"]
    more = {k: pd.concat([v, walk(["2026-12-28"])]) for k, v in bars.items()}
    assert store.frames_fingerprint(store.up_to(more, D(24))) == b["data_fingerprint"]           # later bars don't change it
    before = (tmp_path / "d.json").read_text()
    decide(t, tmp_path, more, D(24))
    assert (tmp_path / "d.json").read_text() == before


# ---------- the second backtest ----------
def decisions(day, b):
    rows = sb.scan_records(("TQQQ", "bull", b, {x: "risk_on" for x in b.index}, CFG, {}))
    mine = [r for r in rows if str(r["time"].date()) == day]
    return {r["decided"].strftime("%H:%M") for r in mine}, mine


def test_the_second_backtest_decides_when_the_scanner_scans():
    normal, rows = decisions("2026-12-22", walk(["2026-12-18", "2026-12-21", "2026-12-22"]))
    assert (min(normal), max(normal)) == ("08:45", "14:05")
    assert all(r["decided"] == r["time"] + sb.BAR == r["first_slot"] for r in rows)
    half, _ = decisions("2026-12-24", walk(["2026-12-22", "2026-12-23", "2026-12-24"]))
    assert (min(half), max(half)) == ("08:45", "11:05")
    fed, _ = decisions("2027-01-27", walk(["2027-01-25", "2027-01-26", "2027-01-27"]))
    assert "12:40" in fed and "12:45" not in fed and "12:55" not in fed and "13:00" in fed


TICKET = dict(entry=100, stop=99, target=102)
row = lambda t, o=100, h=101, lo=99.5, c=100, v=10.0: (at("2026-12-22 " + t), o, h, lo, c, v)


def after(*rows, quiet=(), slot="14:05"):
    d = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "volume"]).set_index("t")
    return sb.play_scan(d, **TICKET, first=at("2026-12-22 " + slot), last=at("2026-12-22 14:20"), quiet={at("2026-12-22 " + q) for q in quiet})


def test_a_hole_that_could_hide_a_stop_leaves_the_trade_open_to_doubt():
    whole = [row("14:05"), row("14:10"), row("14:15"), row("14:20", c=100.5)]
    assert after(*whole)[:2] == (0.5, "flat")
    assert after(whole[0], *whole[2:])[1] == "unresolved" and after(whole[0], *whole[2:], quiet=["14:10"])[1] == "flat"
    assert after(*whole[:3])[1] == "unresolved"                                                  # no bar to sell on
    assert after(whole[0], row("14:10", lo=98), row("14:20"))[:2] == (-1.0, "stop")              # settled before the hole
    assert after(whole[0], row("14:10", o=97, lo=96), *whole[2:])[:2] == (-3.0, "stop")
    assert after(row("14:05", v=0.0), *whole[1:])[1] == "no fill"
    assert after(*whole[1:])[1] == "unresolved" and after(*whole[1:], quiet=["14:05"])[1] == "no fill"
    assert after(row("14:05", o=101, lo=100.5), *whole[1:])[1] == "no fill"


def test_both_backtests_are_reported_and_only_the_first_decides():
    rows = sb.scan_records(("TQQQ", "bull", walk(["2026-12-18", "2026-12-21", "2026-12-22"]), {}, CFG, {}))
    out = sb.scan_report(pd.DataFrame(rows), CFG)
    assert out["method"] == 3 and {"n", "unresolved", "no_fill"} <= set(out["live rules"]) and sb.METHOD == 2


# ---------- exact numbers ----------
def test_a_result_a_hair_over_zero_is_not_rounded_to_zero():
    r = pd.DataFrame([("TQQQ", at("2026-12-22 10:00"), "risk_on", 9, True, True, True, 50.0, 0.02 + 0.00001, "target", at("2026-12-22 10:00"), 0.5)],
                     columns=sb.RECORD_COLS)
    avg = sb.stats(sb.pick(r, lambda x: True), 1, {})["avg_r"]
    assert 0 < avg < 0.0001
    assert trial.decision(dt.date(2027, 3, 22), trial.terms(), dict(avg_r=avg), None, []).startswith("Continue")


def test_the_research_check_rebuilds_the_corrected_result_too():
    names = [c.__name__ for c in verify.RESEARCH]
    assert "check_corrected" in names and "check_corrected" not in [c.__name__ for c in verify.CHECKS]


def test_an_update_must_pass_the_whole_release_check():
    text = (verify.HERE / "update.sh").read_text()
    assert "verify.py" in text and text.index("verify.py") < text.index("git merge")
