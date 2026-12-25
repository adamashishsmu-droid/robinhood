import datetime as dt
import json

import pandas as pd
import pytest

import agents
import data
import live_grades as lg
import positions as pos
import scanner
import signals
import trial
import verify

CFG = scanner.load_cfg()
CT = scanner.CT
TS = pd.Timestamp("2026-12-22 10:00", tz=CT)
EMPTY = {"position": [], "watch": []}


def replies(ts=TS):
    return verify.replies_at(verify.a_trend(CFG, ts), "TQQQ", CFG, ts)


# ---------- grading ----------
def test_live_scalp_grade_equals_the_backtest_grade():
    n, bad = verify.same_grade({**verify.a_trend(CFG, pd.Timestamp("2026-12-22 14:00", tz=CT))}, CFG, ["TQQQ"])
    assert n == 12 and bad == []


def test_stop_is_the_scanner_rule():
    texts, now = replies()
    v = lg.grade_scalp(*lg.parse(texts), CFG, "TQQQ", now, 0.0)
    b = lg.parse(texts)[0][("TQQQ", "5minute")]
    import indicators as ind
    low, atr = b["low"].iloc[-6:].min(), ind.atr(b, 14).iloc[-1]
    assert v["stop"] == pytest.approx(min(low - 0.01, v["entry"] - atr), abs=0.011)


@pytest.mark.parametrize("change", [
    lambda t: t[:-1],                                                    # no quotes
    lambda t: t[1:],                                                     # no bars for the stock
    lambda t: [t[0].replace("bars", "nothing")] + t[1:],                 # a reply in another shape
    lambda t: ["rate limited"],
])
def test_bad_data_is_a_no_without_asking_the_orchestrator(change):
    texts, now = replies()
    v, title, body = verify.full_path(CFG, texts, "TQQQ", now, change)
    assert v["verdict"] == "NO" and v["ticket"] is None and "No usable data" in body


def test_missing_bid_or_ask_and_wide_spread():
    texts, now = replies()
    bars, quotes = lg.parse(texts)
    last = quotes["TQQQ"]["last"]
    quotes["TQQQ"].update(bid=None)
    with pytest.raises(lg.DataProblem):
        lg.grade_scalp(bars, quotes, CFG, "TQQQ", now)
    quotes["TQQQ"].update(bid=last - 0.20)
    v = lg.grade_scalp(bars, quotes, CFG, "TQQQ", now)
    assert not v["musts_pass"] and v["stop"] and "Spread" in v["summary"]      # levels stay, for the scorecard


def test_vix_spike_halves_the_size(tmp_path, monkeypatch):
    texts, now = replies()
    v = lg.grade_scalp(*lg.parse(texts), CFG, "TQQQ", now, 12.0)
    assert v["risk_scale"] == 0.5 and any("half size" in n for n in v["notes"])
    # a stop wide enough that the $50 risk sets the size, not the $4,000 cash limit
    full, _ = agents.risk_ticket(CFG, "scalp", 50.0, 49.0, None, EMPTY, "TQQQ")
    half, _ = agents.risk_ticket(CFG, "scalp", 50.0, 49.0, None, EMPTY, "TQQQ", v["risk_scale"])
    assert (full["shares"], half["shares"]) == (50, 25)


def test_entry_window_half_day_and_release():
    at = lambda d, h, m: lg.entry_window(dt.datetime(2026, 12, d, h, m, tzinfo=CT), CFG)[0]
    assert at(22, 10, 0) and not at(22, 8, 40) and not at(22, 14, 20)
    assert at(24, 11, 0) and not at(24, 11, 30) and not at(25, 10, 0)            # Dec 24 closes at noon
    cfg = dict(CFG, calendar={"events": ["2026-12-22 10:00"], "quiet_minutes_before": 15})
    assert not lg.entry_window(dt.datetime(2026, 12, 22, 9, 50, tzinfo=CT), cfg)[0]


def test_pullback_adds_todays_partial_bar():
    from tests.helpers import pullback_chart
    now = dt.datetime(2026, 12, 22, 10, 0, tzinfo=CT)
    d = pullback_chart(end=dt.date(2026, 12, 21))
    d.index = d.index.tz_localize("UTC")
    names = ["UPS", "SPY", "QQQ", "XLI"]
    last = float(d["high"].iloc[-1]) + 0.5
    texts = [verify.raw_bars(t, d, "day") for t in names] + [verify.raw_quotes({t: (last, last - .01, last) for t in names}, now)]
    bars, quotes = lg.parse(texts)
    v = lg.grade_pullback(bars, quotes, CFG, "UPS", now, "XLI", 16.0, dt.date(2027, 3, 1))
    checks = {c["name"]: c for c in v["checks"]}
    assert checks["Turned up"]["pass"] and f"prior high {d['high'].iloc[-1]:.2f}" in checks["Turned up"]["value"]
    assert {"Earnings", "Market", "Sector"} <= set(checks) and v["entry"] == round(last + 0.05, 2)


def test_plan_asks_for_enough_bars_across_a_holiday():
    now = dt.datetime(2026, 12, 28, 9, 0, tzinfo=CT)                            # Monday after Christmas
    calls = lg.plan(CFG, "SOXL", "scalp", now)
    start = {a["symbols"][0]: a["start_time"] for t, a in calls if t == lg.HISTORICALS}
    assert start["SOXL"] == "2026-12-22T14:30:00Z"                               # 42 (half day) + 78 + 78 bars
    assert start["SPY"] == "2026-12-24T14:30:00Z"


def test_lane_2_score_is_added_up():
    news, day = {"catalyst": "Investor day", "catalyst_date": "2026-12-28", "catalyst_source": "Company site",
                 "earnings_date": "2027-01-26", "sentiment": "neutral"}, dt.date(2026, 12, 22)
    row = lambda name, ok: {"name": name, "kind": "x", "pass": ok}
    good = [row(n, True) for n in agents.lane2.CHECKS]
    up = lambda checks, **k: agents.add_up({"checks": checks}, dict(news, **k), day, CFG)
    v = up(good)
    assert (v["score"], v["musts_pass"]) == (10, True)
    assert up([row("RSI(14) 50-70", False)] + [c for c in good if c["name"] != "RSI"])["score"] == 9
    assert up(good[:-2])["score"] == 8                                   # a check left out is failed
    assert up(good[1:])["musts_pass"] is False and up([])["musts_pass"] is False
    assert up(good, sentiment="negative")["score"] == 9                  # news and catalyst come from the news agent
    for bad in (dict(catalyst=None), dict(earnings_date=None), dict(earnings_date="2026-12-28"), dict(earnings_date="soon"),
                dict(earnings_date="2026-10-28")):
        assert up(good, **bad)["musts_pass"] is False


# ---------- raw replies and news ----------
def test_raw_tool_replies_reach_python(monkeypatch):
    lines = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": agents.AV + "NEWS_SENTIMENT"},
                                                             {"type": "tool_use", "id": "2", "name": "WebSearch"}]}},
             {"type": "user", "message": {"content": [
                 {"type": "tool_result", "tool_use_id": "1", "content": '{"Information": "25 requests per day"}'},
                 {"type": "tool_result", "tool_use_id": "2", "content": [{"type": "text", "text": "headlines"}]}]}},
             {"type": "result", "is_error": False, "result": '{"red_flags": [], "news_source": "news feed"}'}]

    class Out:
        returncode, stderr, stdout = 0, "", "\n".join(map(json.dumps, lines))
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: Out())
    _, got = agents.call_claude("x", [agents.AV + "NEWS_SENTIMENT"], builtin="WebSearch")
    assert [(r["name"], r["ok"]) for r in got] == [(agents.AV + "NEWS_SENTIMENT", True), ("WebSearch", True)]
    assert agents.news_status(got) == "web search only"
    assert agents.news_status(got[:1]) == "none"


def test_news_source_comes_from_the_replies_not_the_model(monkeypatch):
    monkeypatch.setattr(agents, "call_claude", lambda *a: ('{"news_source": "news feed"}', []))
    assert agents.run_claude("x", agents.NEWS_READ)["news_source"] == "none"


def test_calendar_gap():
    day = dt.date(2027, 1, 4)
    cal = lambda *events, through="2027-06-30": {"calendar": {"events": list(events), "covered_through": through}}
    assert "nothing listed" in agents.calendar_gap(cal("2026-12-23 07:30"), day)
    assert agents.calendar_gap(cal("2027-01-08 07:30"), day) == ""
    assert "(not set)" in agents.calendar_gap({"calendar": {"events": ["2027-01-08 07:30"]}}, day)
    assert agents.calendar_gap(CFG, dt.date(2026, 12, 24)) == ""                  # a quiet week isn't a gap
    assert agents.calendar_gap(CFG, dt.date(2027, 1, 28))                         # February still to add


def test_fed_day_blocks_scalps_for_15_minutes():
    at = lambda h, m: lg.entry_window(dt.datetime(2027, 1, 27, h, m, tzinfo=CT), CFG)[0]
    assert at(12, 44) and not at(12, 45) and not at(12, 59) and at(13, 0)


# ---------- old and missing prices ----------
def test_scan_stops_on_old_index_bars(tmp_path, monkeypatch):
    s = scanner.Scanner(CFG, done_path=tmp_path / "done.txt")
    now = dt.datetime(2026, 12, 22, 10, 0, 20, tzinfo=CT)
    old = verify.a_trend(CFG, pd.Timestamp("2026-12-22 09:20", tz=CT))
    pushes = []
    monkeypatch.setattr(scanner.data, "get_bars", lambda *a, **k: old)
    monkeypatch.setattr(scanner.alerts, "push", lambda c, title, *a, **k: pushes.append(title))
    assert s.scan(now) == [] and s.scan(now) == []
    assert pushes == ["Scanner: price data is old"]                              # one push a day


def test_missing_daily_bar_is_rebuilt():
    idx = pd.DatetimeIndex(["2026-12-18", "2026-12-21", "2026-12-23"]).tz_localize(CT)
    daily = pd.DataFrame(dict(open=10.0, high=11.0, low=9.0, close=10.0, volume=780.0), index=idx)
    t = pd.DatetimeIndex([x for d in ("2026-12-21", "2026-12-22", "2026-12-23")
                          for x in pd.date_range(f"{d} 08:30", periods=78, freq="5min", tz=CT)])
    m = pd.DataFrame(dict(open=20.0, high=22.0, low=19.0, close=21.0, volume=5.0), index=t)
    out, added = data.fill_days(daily, m, dt.date(2026, 12, 23))
    assert added == [dt.date(2026, 12, 22)] and len(out) == 4
    assert out.iloc[-2].tolist() == [20.0, 22.0, 19.0, 21.0, 780.0]               # volume scaled 390 -> 780
    assert out.iloc[-1]["close"] == 10.0                                         # today is left alone


# ---------- linking signals to fills ----------
def go(minutes_ago=5, **k):
    sent = dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes_ago)
    return dict(ticker="SOXL", lane="scalp", verdict="GO", time=sent.isoformat(), sent_at=sent.isoformat(), signal_id="sig-1",
                review_id="r1", rule_version="scalp-x", ticket=dict(entry=38.65, stop=38.10, target=39.11, shares=90),
                verifier={"quote": {"ask": 38.60}}, **k)


def desk(tmp_path, *verdicts):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "verdicts.jsonl").write_text("".join(json.dumps(v) + "\n" for v in verdicts))
    for v in verdicts:
        signals.mark_sent(v, tmp_path / "logs" / "sent.jsonl", dt.datetime.fromisoformat(v["sent_at"]))
    return tmp_path / "positions.toml"


def test_fill_is_linked_and_r_uses_the_planned_stop(tmp_path):
    p = desk(tmp_path, go())
    pos.add("SOXL", "scalp", 100, 38.62, 0, 0, path=p)
    pos.close("SOXL", 38.88, path=p)
    t = pos.journal(p)[0]
    assert t["signal"] == "sig-1" and t["rule_version"] == "scalp-x" and t["overnight"] is False
    assert t["slip_cents"] == 2.0 and t["r_basis"] == "plan" and t["r"] == 0.5       # 0.26 / 0.52


def test_old_go_is_not_linked_and_your_own_stop_wins(tmp_path):
    p = desk(tmp_path, go(minutes_ago=45))
    pos.add("SOXL", "scalp", 100, 38.60, 38.00, 39.00, path=p)
    pos.close("SOXL", 38.90, path=p)
    t = pos.journal(p)[0]
    assert t["signal"] == "own" and "plan_stop" not in t and (t["r"], t["r_basis"]) == (0.5, "stop")


def test_first_stop_on_a_trade_without_one_counts_for_r(tmp_path):
    p = desk(tmp_path)
    pos.add("SOXL", "scalp", 100, 38.60, 0, 0, path=p)
    pos.move_stop("SOXL", 38.00, path=p)
    pos.move_stop("SOXL", 38.60, path=p)
    pos.close("SOXL", 38.90, path=p)
    assert pos.journal(p)[0]["r"] == 0.5                                          # not measured from the moved stop


def test_rule_version_moves_with_a_rule_only():
    v = signals.rule_version(CFG, "scalp")
    assert v == signals.rule_version(dict(CFG, alerts={"mode": "x"}), "scalp")
    assert v != signals.rule_version(dict(CFG, scalp=dict(CFG["scalp"], min_adx=19)), "scalp")


# ---------- the trial ----------
def closed(pnl, **k):
    return dict(lane="scalp", opened="2026-12-28", pnl=pnl, r=pnl / 50, overnight=False, signal="s", **k)


def test_trial_decisions():
    t = trial.terms()
    f = trial.fills([closed(-250), closed(-250), dict(closed(-900), opened="2026-12-22")], t)
    assert f["n"] == 2 and "lost $500" in trial.stops(f, t)[0]                    # earlier trades don't count
    bought = lambda cents: dict(closed(0), entry=50 + cents / 100, plan_ask=50.0)       # counts before it's sold
    slow = trial.fills([], t, [bought(3)] * 20)
    assert "3c over the ask" in trial.stops(slow, t)[0] and trial.cost(slow, t) == 3
    assert trial.stops(trial.fills([], t, [bought(9)] * 19), t) == []    # too few to judge
    good, thin = dict(avg_r=0.08, low=0.01), dict(avg_r=0.05, low=-0.01)
    mar, jun = dt.date(2027, 3, 22), dt.date(2027, 6, 16)
    assert trial.decision(dt.date(2027, 1, 7), t, thin, thin, []).startswith("Running")
    assert trial.decision(mar, t, dict(avg_r=-0.01, low=-0.1), thin, []).startswith("STOP")
    assert trial.decision(mar, t, thin, thin, []).startswith("Continue")
    assert trial.decision(jun, t, good, good, []) == "PASS"
    assert trial.decision(jun, t, good, thin, []).startswith("FAIL")              # must also beat the baseline


def test_each_review_is_decided_once_on_data_up_to_its_date(tmp_path, monkeypatch):
    import research_store as store
    t, path, seen = trial.terms(), tmp_path / "d.json", []
    interim, final = dt.date(2027, 3, 22), dt.date(2027, 6, 16)
    result = dict(avg_r=0.05, low=0.01, high=0.1)

    def fake(records, cfg, t, f, until):
        seen.append(until)
        return {}, result, dict(low=0.01)
    monkeypatch.setattr(trial, "backtest", fake)
    monkeypatch.setattr(store, "missing", lambda *a: [])
    run = lambda day: trial.reviews(day, t, {}, lambda skip: None, CFG, [], [], path=path)
    assert run(interim - dt.timedelta(days=1)) == ([], "") and seen == []
    out, _ = run(final + dt.timedelta(days=9))                                      # first run is late: both, in order
    assert seen == [interim, final] and "Continue" in out[0] and out[1].endswith("PASS")
    result["avg_r"] = -1
    assert run(final + dt.timedelta(days=20)) == ([], "") and len(seen) == 2         # nothing is decided twice
    path.unlink()
    assert "STOP" in run(interim)[0][0]
    assert "interim review" in trial._decisions(t, path)["stop"]["why"]
    assert run(final) == ([], "")                                                    # a stop is final
    path.unlink()                                                                    # a loss after the review date
    trial.keep(t, "stop", {"why": "lost $600", "on": "2027-06-25", "by": "limit"}, path)
    result["avg_r"] = 0.05
    assert [x[-4:] for x in run(final + dt.timedelta(days=15))[0]][1] == "PASS"      # doesn't rewrite the review
    path.unlink()
    monkeypatch.setattr(store, "missing", lambda *a: ["2027-01-14: everything"])
    assert "can't be decided" in run(interim)[1] and not path.exists()
