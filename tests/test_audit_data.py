"""Audit step 3: only a finished, current and consistent market picture is graded. Each test failed on c12b20f."""
import datetime as dt
import json

import pandas as pd
import pytest

import agents
import data
import data_checks
import lane2
import live_grades as lg
import scanner
import verify
from tests.test_safety import BARS, CFG, LAST, T_NOW, TEXTS, TS, bars_text, quotes

CT = scanner.CT


def edit(text, change, i=None):
    """The reply with `change` applied to its bars (or to bar i), or to its quotes."""
    d = json.loads(text)
    for r in d["data"]["results"]:
        if "bars" in r:
            for b in r["bars"] if i is None else [r["bars"][i]]:
                change(b)
        else:
            change(r["quote"])
    return json.dumps(d)


def stamped(form):
    """The quotes with their time written another way."""
    return TEXTS[:-1] + [edit(TEXTS[-1], lambda q: q.update(venue_bid_time=form))]


def grade_twice(first, second=None, now=T_NOW, vix=(16.0, 0.0), monkeypatch=None):
    """The real agents.python_grade; only the reply texts, the clock and VIX are made up."""
    monkeypatch.setattr(data, "vix_change", lambda *a, **k: vix)
    replies = [first, second or first]
    monkeypatch.setattr(lg, "fetch", lambda calls, cfg: replies.pop(0) if len(replies) > 1 else replies[0])
    return agents.python_grade(CFG, "TQQQ", "scalp", now, clock=lambda: now)


def test_control_good_data_is_graded(monkeypatch):
    v = grade_twice(TEXTS, monkeypatch=monkeypatch)
    assert "data_problem" not in v and v["musts_pass"]
    assert v["data"]["last_bar"].startswith("2026-12-22T10:00") and v["data"]["fetched_at"] and v["quote"]["time"]


CENTRAL = T_NOW.isoformat()
@pytest.mark.parametrize("when,ok", [
    (CENTRAL, True), (T_NOW.astimezone(dt.timezone.utc).isoformat(), True),
    ((T_NOW + dt.timedelta(hours=1)).isoformat(), False), ((T_NOW - dt.timedelta(minutes=5)).isoformat(), False),
    (T_NOW.replace(tzinfo=None).isoformat(), False), ("soon", False), (None, False)])
def test_quote_times_are_read_with_their_offset(when, ok, monkeypatch):
    v = grade_twice(stamped(when), monkeypatch=monkeypatch)
    assert ("data_problem" not in v) is ok, v.get("data_problem")


def test_an_old_ask_next_to_a_fresh_bid_is_refused(monkeypatch):
    old = (T_NOW - dt.timedelta(minutes=10)).isoformat()
    v = grade_twice(TEXTS[:-1] + [edit(TEXTS[-1], lambda q: q.update(venue_ask_time=old))], monkeypatch=monkeypatch)
    assert "ask" in v["data_problem"]


def forming_only(t):
    """Today's finished bars have no volume; only the bar still forming has some."""
    b = BARS[t].copy()
    b.loc[b.index.date == TS.date(), "volume"] = 0.0
    tip = b.iloc[[-1]].assign(volume=9e6)
    tip.index = [TS + pd.Timedelta(minutes=5)]
    return bars_text(t, pd.concat([b, tip]))


def conflicting():
    return edit(TEXTS[0], lambda b: b.update(close_price="1.0", low_price="1.0"), -3)


@pytest.mark.parametrize("name,texts", [
    ("volume only in the bar still forming", TEXTS[:2] + [forming_only("QQQ")] + TEXTS[3:]),
    ("two answers that disagree", TEXTS + [conflicting()]),
    ("two quotes that disagree", TEXTS + [quotes(ask=LAST["TQQQ"] + 0.1)]),
    ("infinite price", [edit(TEXTS[0], lambda b: b.update(high_price="inf"), -4)] + TEXTS[1:]),
    ("infinite volume", [edit(TEXTS[0], lambda b: b.update(volume=float("inf")), -4)] + TEXTS[1:]),
    ("a bar from later today", [edit(TEXTS[0], lambda b: b.update(begins_at="2026-12-22T18:00:00Z"), -1)] + TEXTS[1:]),
    ("bar times with no zone", [edit(TEXTS[0], lambda b: b.update(begins_at=b["begins_at"].rstrip("Z")))] + TEXTS[1:]),
    ("bars that start after the open", TEXTS[:1] + [bars_text("SPY", BARS["SPY"].iloc[-5:])] + TEXTS[2:]),
    ("newest finished bar missing", [bars_text("TQQQ", BARS["TQQQ"].iloc[:-1])] + TEXTS[1:])])
def test_an_unsafe_picture_is_refused_on_both_tries(name, texts, monkeypatch):
    assert grade_twice(texts, monkeypatch=monkeypatch).get("data_problem"), name


def test_a_late_bar_is_fetched_once_more(monkeypatch):
    late = [bars_text("TQQQ", BARS["TQQQ"].iloc[:-1])] + TEXTS[1:]
    assert "data_problem" not in grade_twice(late, TEXTS, monkeypatch=monkeypatch)


def test_the_same_answer_twice_is_fine(monkeypatch):
    assert "data_problem" not in grade_twice(TEXTS + TEXTS, monkeypatch=monkeypatch)


# ---------- VIX ----------
def vix(monkeypatch, daily, five=None):
    def get(tickers, interval="5m", period="5d"):
        rows = daily if interval == "1d" else five or {}
        if not rows:
            return {}
        return {"^VIX": pd.DataFrame(dict(close=list(rows.values())), index=pd.DatetimeIndex(list(rows)).tz_localize(CT))}
    monkeypatch.setattr(data, "get_bars", get)


at = lambda *a: dt.datetime(*a, tzinfo=CT)


def test_vix_is_compared_with_the_session_before(monkeypatch):
    vix(monkeypatch, {"2026-12-22": 19.0, "2026-12-24": 20.0})                             # Yahoo dropped Dec 23
    assert data.vix_change(at(2026, 12, 24, 10, 0)) == (None, None)
    vix(monkeypatch, {"2026-12-22": 19.0, "2026-12-24": 20.0}, {"2026-12-23 09:00": 15.0, "2026-12-23 14:55": 16.0})
    assert data.vix_change(at(2026, 12, 24, 10, 0)) == (20.0, 25.0)                        # rebuilt from 5-minute bars
    vix(monkeypatch, {"2026-12-24": 16.0, "2026-12-28": 20.0})                             # over a holiday and an early close
    assert data.vix_change(at(2026, 12, 28, 10, 0)) == (20.0, 25.0)
    assert data.vix_change(at(2026, 12, 28, 8, 40), dt.time(8, 30)) == (20.0, 25.0)


def test_a_vix_that_is_not_a_number_is_no_reading(monkeypatch):
    vix(monkeypatch, {"2026-12-23": 16.0, "2026-12-24": float("inf")})
    assert data.vix_change(at(2026, 12, 24, 10, 0)) == (None, None)


# ---------- lane 2 ----------
def test_lane_2_keeps_its_quote_and_checks_finished_bars_only():
    from tests.test_lane2 import NOW as L_NOW, grade, replies
    v = grade(replies())
    assert v["quote"]["time"] and v["quote"]["ask"] and v["data"]["last_bar"]
    texts = replies()
    five = next(i for i, x in enumerate(texts) if '"5minute"' in x and '"SPY"' in x)
    start = L_NOW.replace(hour=8, minute=30).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M")

    def drained(b):
        if b["begins_at"] >= start:
            b["volume"] = 0
    texts[five] = edit(texts[five], drained)
    d = json.loads(texts[five])
    tip = dict(d["data"]["results"][0]["bars"][-1], volume=9e6)
    tip["begins_at"] = pd.Timestamp(L_NOW).floor("5min").tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    d["data"]["results"][0]["bars"].append(tip)
    texts[five] = json.dumps(d)
    with pytest.raises(lg.DataProblem, match="volume"):
        grade(texts)
