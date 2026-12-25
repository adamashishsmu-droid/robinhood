"""Lane 2 is graded in Python from raw Robinhood replies. Nothing here reaches Claude or Yahoo."""
import copy
import datetime as dt
import json

import numpy as np
import pandas as pd
import pytest

import agents
import data
import indicators as ind
import lane2
import live_grades as lg
import scanner
import settings
import signals
import verify

CFG = scanner.load_cfg()
CT = scanner.CT
NOW = dt.datetime(2026, 12, 22, 10, 3, tzinfo=CT)
DAYS = pd.bdate_range(end="2026-12-22", periods=202).drop([pd.Timestamp("2026-11-26"), pd.Timestamp("2026-09-07")]).tz_localize(CT)


def daily(step=0.4, wave=2.0, start=100.0, volume=2e6):
    close = start + step * np.arange(200) + wave * np.sin(np.arange(200) / 2.5)
    d = pd.DataFrame(dict(open=close - 0.2, high=close + 1.0, low=close - 1.0, close=close), index=DAYS)
    d["volume"] = np.where(d["close"].diff() > 0, volume * 1.5, volume)
    return d


def five_minute(price, days=("2026-12-21", "2026-12-22")):
    idx = pd.DatetimeIndex([t for day in days for t in pd.date_range(f"{day} 08:30", f"{day} 14:55", freq="5min", tz=CT)
                            if t < pd.Timestamp(NOW).floor("5min")])
    c = price + 0.01 * np.arange(len(idx))
    return pd.DataFrame(dict(open=c, high=c + 0.05, low=c - 0.05, close=c, volume=1e5), index=idx)


def day(x):
    return dt.date.fromisoformat(x)


def replies(stock=None, now=NOW):
    d, q = daily() if stock is None else stock, daily(0.1, 0.5, 600)
    spy = five_minute(700)
    qqq = five_minute(float(q["close"].iloc[-1]) - 1)
    last = {"ACME": float(d["close"].iloc[-1]), "QQQ": float(qqq["close"].iloc[-1]) + 0.1, "SPY": float(spy["close"].iloc[-1]) + 0.1}
    return [verify.raw_bars("ACME", d.iloc[:-1], "day"), verify.raw_bars("QQQ", q.iloc[:-1], "day"),
            verify.raw_bars("ACME", five_minute(last["ACME"] - 0.2, ["2026-12-22"])), verify.raw_bars("SPY", spy), verify.raw_bars("QQQ", qqq),
            verify.raw_quotes({t: (p, p - 0.01, p) for t, p in last.items()}, now),
            json.dumps({"data": {"symbol": "ACME", "filings": [{"form_type": "10-Q", "cik": "7"}]}})]


def grade(texts, vix=0.0, filed=()):
    return lane2.grade_replies(texts, CFG, "ACME", NOW, vix, [(f, day(d)) for f, d in filed])


def test_every_number_comes_from_python():
    v = grade(replies())
    assert [c["name"] for c in v["checks"]] == list(lane2.CHECKS) and v["grader"] == "python"
    assert {c["name"]: c["kind"] for c in v["checks"]} == lane2.CHECKS
    assert v == grade(replies())                                       # the same data always gives the same grade
    d = lane2.with_price(lg._daily(*lg.parse(replies()), "ACME", NOW), v["price"])
    atr = float(ind.atr(d).iloc[-1])
    assert v["entry"] == round(v["price"] + 0.05, 2)
    assert 0 <= (v["entry"] - atr) - v["stop"] < 0.0101
    assert v["target"] == round(v["entry"] + 2 * (v["entry"] - v["stop"]), 2)
    assert f"{float(ind.adx(d).iloc[-1]):.1f}" in v["checks"][1]["value"]
    assert v["market"] == "risk_on" and v["risk_scale"] == 1.0 and grade(replies(), 9.0)["risk_scale"] == 0.5


def test_a_falling_stock_fails_the_trend():
    v = grade(replies(daily(step=-0.3, start=200)))
    assert v["musts_pass"] is False and v["checks"][0]["pass"] is False


@pytest.mark.parametrize("filed, ok, note", [
    ([("424B5", "2026-12-21")], False, False), ([("424B5/A", "2026-12-18")], False, False), ([("424B5", "2026-12-16")], True, False),
    ([("S-3ASR", "2026-12-22")], True, True), ([("424B2", "2026-12-22")], True, True), ([("4", "2026-12-22")], True, False)])
def test_a_share_sale_filing_is_a_no(filed, ok, note):
    v = grade(replies(), filed=[(f.split("/")[0], d) for f, d in filed])
    assert next(c for c in v["checks"] if c["name"] == "Offering")["pass"] is ok
    assert bool(v["notes"]) is note


def test_missing_or_old_data_is_never_graded(monkeypatch):
    good = replies()
    old = replies(now=NOW - dt.timedelta(minutes=5))
    halted = [t.replace('"active"', '"halted"') for t in good]
    cut = lambda d: d.drop(pd.Timestamp("2026-12-21", tz=CT)).iloc[:-1]                 # gone for the stock and for QQQ
    no_monday = [verify.raw_bars("ACME", cut(daily()), "day"), verify.raw_bars("QQQ", cut(daily(0.1, 0.5, 600)), "day")] + good[2:]
    monkeypatch.setattr(data, "vix_change", lambda **k: (15.0, 0.0))
    monkeypatch.setattr(data, "sec_filings", lambda t, company, since: [])
    run = lambda texts: lane2.grade(CFG, "ACME", NOW, fetcher=lambda *a: texts, clock=lambda: NOW)
    assert "data_problem" not in run(good)
    for bad in [good[:i] + good[i + 1:] for i in range(7)] + [old, halted, no_monday, []]:
        assert run(bad)["data_problem"]
    monkeypatch.setattr(data, "vix_change", lambda **k: (None, None))
    assert "VIX" in run(good)["data_problem"]

    def boom(*a):
        raise RuntimeError("timeout")
    monkeypatch.setattr(data, "vix_change", lambda **k: (15.0, 0.0))
    assert "RuntimeError" in lane2.grade(CFG, "ACME", NOW, fetcher=boom)["data_problem"]
    monkeypatch.setattr(data, "sec_filings", boom)
    assert "SEC filing list" in run(good)["data_problem"]


def test_support_and_runs():
    close = pd.Series([1, 2, 3, 4, 5, 4.5])
    assert lane2.up_run(close) == 4 and lane2.up_run(pd.Series([1, 2, 3, 2, 9])) == 0      # today isn't counted
    d = daily()
    assert lane2.support_below(d, dict(price=100.0, sma20=101.0, sma50=102.0)) is None     # everything is above
    s = dict(price=1000.0, sma20=990.0, sma50=900.0)
    assert lane2.support_below(d, s) == 990.0


def test_sec_list_is_complete_or_an_error(monkeypatch):
    sec = {"tickers": ["ACME"], "filings": {"recent": {"form": ["424B5/A", "4"], "filingDate": ["2026-12-21", "2026-12-10"]}, "files": []}}
    monkeypatch.setattr(data, "_sec", lambda url: sec if url.endswith("CIK0000000007.json") else None)
    assert lane2.filings("ACME", 7, day("2026-12-19")) == [("424B5", day("2026-12-21"))]
    for bad in (dict(sec, tickers=["OTHER"]), dict(sec, filings=dict(sec["filings"], recent={"form": [], "filingDate": []})),
                dict(sec, filings={"recent": {"form": ["4"], "filingDate": ["2026-12-22"]}, "files": [{"name": "older"}]})):
        monkeypatch.setattr(data, "_sec", lambda url: bad)
        with pytest.raises(lg.DataProblem):
            lane2.filings("ACME", 7, day("2026-12-19"))
    assert lane2.company_number(replies(), "ACME") == 7
    with pytest.raises(lg.DataProblem):
        lane2.company_number(replies(), "OTHER")


def test_the_fetch_asks_only_for_market_data(monkeypatch):
    seen = {}
    monkeypatch.setattr(agents, "call_claude", lambda p, tools, *a: seen.update(tools=tools) or ("", [dict(ok=True, text="x"), dict(ok=False, text="y")]))
    assert lane2.fetch(lane2.plan(CFG, "ACME", NOW), CFG) == ["x"]
    assert [t.removeprefix(agents.RH) for t in seen["tools"]] == [lg.HISTORICALS, lg.QUOTES, lane2.FILINGS]
    assert not set(seen["tools"]) & set(agents.BLOCKED)


def test_a_full_review_uses_the_python_grade(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    monkeypatch.setattr(data, "vix_change", lambda **k: (15.0, 0.0))
    monkeypatch.setattr(lane2, "grade", lambda cfg, t, now: grade(replies()))
    prompts = []

    def run(prompt, *a, **k):
        prompts.append(prompt)
        return ({"catalyst": "Investor day Dec 28", "earnings_date": "2027-02-10", "sentiment": "positive", "blocks": [],
                 "news_source": "web search only", "catalyst_date": "2026-12-28", "catalyst_source": "Company site", "checked": dict(halt="clear", offering="clear", release="clear", earnings="clear")} if "News and catalyst" in prompt else {"verdict": "GO"})
    v = agents.review(CFG, "ACME", "catalyst", "morning idea: investor day", NOW, runner=run, book={"position": [], "watch": []})
    assert len(prompts) == 2 and "a lead to check, not proof): morning idea: investor day" in prompts[0]
    assert v["score"] == 10 - sum(c["kind"] == "GRADE" and not c["pass"] for c in v["verifier"]["checks"])
    assert v["ticket"]["entry"] == v["verifier"]["entry"] and v["review_version"].startswith("review-")
    monkeypatch.setattr(lane2, "grade", lambda cfg, t, now: grade(replies(), filed=[("424B5", "2026-12-22")]))
    assert agents.review(CFG, "ACME", "catalyst", "", NOW, runner=run, book={"position": [], "watch": []})["verdict"] == "NO"
    with pytest.raises(ValueError, match="no review for the earnings lane"):
        agents.review(CFG, "ACME", "earnings", "", NOW, runner=run)


def test_review_version_moves_with_the_review_step_only():
    a = signals.review_version(CFG)
    cfg = copy.deepcopy(CFG)
    cfg["scalp"]["min_score"] = 8                          # a scalp rule moves the rule version instead
    assert signals.review_version(cfg) == a
    cfg["schedule"]["last_entry_minutes_before_close"] = 30
    assert signals.review_version(cfg) != a


def test_settings_mistakes_are_caught():
    assert settings.problems(CFG) == []
    cfg = copy.deepcopy(CFG)
    cfg["schedule"]["closed_days"].append("Dec 25")
    cfg["tickers"]["bull"].append("NEW")
    cfg["scalp"]["max_risk"] = 0
    assert len(settings.problems(cfg)) == 3


def test_yesterdays_vix_does_not_size_an_8_40_idea(monkeypatch):
    bars = pd.DataFrame({"close": [16.0, 20.0]}, index=pd.DatetimeIndex(["2026-12-18", "2026-12-21"]).tz_localize(CT))
    monkeypatch.setattr(data, "get_bars", lambda *a, **k: {"^VIX": bars})
    at = NOW.replace(hour=8, minute=40)
    assert data.vix_change(at) == (20.0, 25.0) and data.vix_change(at, dt.time(8, 30)) == (None, None)


def test_a_filing_to_read_reaches_the_phone_and_the_dashboard(tmp_path, monkeypatch):
    import dashboard
    note = "Read this filing first: S-1 filed 2026-12-22"
    v = dict(ticker="ACME", lane="catalyst", verdict="NO", score=9, reason="r", ticket=None, problems=[], news={},
             verifier={"checks": [], "notes": [note]}, time=NOW.isoformat())
    monkeypatch.setattr(scanner.agents, "LOGS", tmp_path)
    monkeypatch.setattr(scanner.agents, "review", lambda *a, **k: v)
    monkeypatch.setattr(scanner.agents, "pick_ideas", lambda *a: [("ACME", "why")])
    monkeypatch.setattr(scanner.agents, "take_slot", lambda *a, **k: (True, ""))
    monkeypatch.setattr(scanner.pos, "load", lambda *a: {"position": [], "watch": [], "skip": [], "checked": []})
    monkeypatch.setattr(scanner.pos, "add_checked", lambda *a: None)
    s = scanner.Scanner(CFG, done_path=tmp_path / "done.txt")
    pushed = []
    s._push = lambda title, body, **k: pushed.append(body)
    s.ideas_job(NOW)
    assert note in pushed[0]
    monkeypatch.setattr(dashboard, "_today_jsonl", lambda name, today: [v] if name == "verdicts.jsonl" else [])
    assert note in dashboard.agent_reviews_html(CFG, NOW.date(), NOW)


def test_many_filings_of_one_form_make_one_line():
    d = dt.date
    filed = [("424B2", d(2026, 12, 22))] * 200 + [("424B2", d(2026, 12, 23)), ("FWP", d(2026, 12, 23)), ("424B2", d(2026, 12, 1))]
    assert lane2.by_form(filed, lane2.MAYBE, d(2026, 12, 21)) == ["424B2 filed 2026-12-23 and 200 more", "FWP filed 2026-12-23"]


def test_a_long_weekend_does_not_use_up_the_share_sale_window():
    assert lane2.sale_window(CFG, day("2027-01-19")) == day("2027-01-13")      # Jan 18 is a holiday
    assert lane2.sale_window(CFG, day("2026-12-24")) == day("2026-12-21")


def test_share_class_tickers_match_the_sec_spelling(monkeypatch):
    monkeypatch.setattr(data, "_sec", lambda url: {"tickers": ["BRK-B", "BRK-A"], "filings": {"recent": {"form": ["8-K"], "filingDate": ["2026-12-21"]}}})
    assert data.sec_filings("BRK.B", 1067983, day("2026-12-20")) == [("8-K", day("2026-12-21"))]
    with pytest.raises(ValueError):
        data.sec_filings("BRK", 1067983, day("2026-12-20"))


def test_the_vix_note_comes_first_and_shelves_before_bank_notes():
    v = grade(replies(), 9.0, [("FWP", "2026-12-21"), ("424B2", "2026-12-21"), ("S-3", "2026-12-21")])
    assert "half size" in v["notes"][0] and [n.split(": ")[1].split()[0] for n in v["notes"][1:]] == ["S-3", "424B2", "FWP"]


def test_filing_notes_do_not_reach_the_orchestrator():
    v = grade(replies(), 0.0, [("S-3", "2026-12-21")])
    ask = lambda lane: agents.orchestrator_prompt("ACME", lane, NOW, v, {}, {}, [], 8, CFG)
    assert v["notes"] and "S-3" not in ask("catalyst")


@pytest.mark.parametrize("ticker", ["ACME", "SPY", "QQQ"])
def test_no_volume_today_is_not_graded(ticker):
    texts = replies()
    for i, t in enumerate(texts):
        bars, _ = lg.parse([t])
        if (ticker, "5minute") in bars:
            texts[i] = verify.raw_bars(ticker, bars[(ticker, "5minute")].assign(volume=0))
    with pytest.raises(lg.DataProblem, match="volume"):
        grade(texts)


def test_a_last_trade_far_from_the_quote_is_not_graded():
    texts, price = replies(), grade(replies())["price"]
    _, quotes = lg.parse(texts)
    for bid, ask, ok in ((1.03, 1.031, False), (0.96, 0.97, False), (0.999, 1.001, True), (0.999, 1.04, False), (0.9, 1.1, False), (None, None, False)):
        book = {t: (q["last"], q["bid"], q["ask"]) for t, q in quotes.items()}
        book["ACME"] = (price, bid and round(price * bid, 2), ask and round(price * ask, 2))
        new = [t for t in texts if not lg.parse([t])[1]] + [verify.raw_quotes(book, NOW).replace('"None"', "null")]
        if ok:
            assert grade(new)["price"] == price
        else:
            with pytest.raises(lg.DataProblem):
                grade(new)


def test_missing_opening_bars_are_not_graded():
    texts = replies()
    for i, t in enumerate(texts):
        bars, _ = lg.parse([t])
        if ("ACME", "5minute") in bars:
            texts[i] = verify.raw_bars("ACME", bars[("ACME", "5minute")].iloc[9:])
    with pytest.raises(lg.DataProblem, match="open"):
        grade(texts)
