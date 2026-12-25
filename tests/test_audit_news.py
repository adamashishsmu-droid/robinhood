"""Audit step 2: news that is missing, unsure or contradictory is never a GO. Each test failed on c12b20f."""
import copy
import datetime as dt
import json

import pytest

import agents
import data
from tests.test_safety import CFG, GRADE, NEWS, NOW, heads, review

CLEAR = dict(halt="clear", offering="clear", release="clear", earnings="clear")
GOOD = dict(NEWS, checked=CLEAR)


@pytest.fixture(autouse=True)
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)


def said(**k):
    return dict(GOOD, checked=dict(CLEAR, **k))


def test_control_clear_news_is_still_a_go():
    assert review(news=GOOD)["verdict"] == "GO"


@pytest.mark.parametrize("why", [None, "", "must", "score", "news could not be confirmed"])
def test_a_final_no_is_never_turned_into_a_go(why):
    v = review({"verdict": "NO", "rule_broken": why, "reason": "TQQQ trading halted."}, news=GOOD)
    assert v["verdict"] == "NO" and "GO by" not in v["reason"]


@pytest.mark.parametrize("why", ["halt", "offering", "release", "earnings"])
def test_a_go_that_names_a_broken_rule_is_a_no(why):
    assert review({"verdict": "GO", "rule_broken": why}, news=GOOD)["verdict"] == "NO"
    assert review({"verdict": "GO", "rule_broken": "null"}, news=GOOD)["verdict"] == "GO"


@pytest.mark.parametrize("news", [
    {k: v for k, v in GOOD.items() if k != "checked"}, dict(GOOD, checked="all clear"), said(offering="unknown"),
    said(offering=None), said(offering="maybe"), dict(GOOD, checked=dict(halt="clear", release="clear")),
    said(halt="found"), said(offering="found"), said(release="found"),
    dict(GOOD, red_flags=["TQQQ trading halted"]), dict(GOOD, red_flags=["Trading suspended pending news"]),
    dict(GOOD, red_flags=["TQQQ halted over a rumor, not clear why"]),
    dict(GOOD, red_flags=["Announced a $2B secondary offering this morning"])])
def test_missing_unsure_or_contradictory_safety_answers_block(news):
    v = review(news=news)
    assert v["verdict"] == "NO" and v["problems"]


@pytest.mark.parametrize("flag", ["No trading halt found", "TQQQ is not halted", "Halt lifted, trading resumed Monday",
                                  "New product offering looks weak",
                                  "No sign of a share offering"])
def test_a_flag_that_rules_the_danger_out_does_not_block(flag):
    assert review(news=dict(GOOD, red_flags=[flag]))["verdict"] == "GO"


def test_what_python_already_knows_does_not_need_the_news_agent():
    """Dec 24, 2026: SOXL passed everything and got a NO because the calendar "couldn't be confirmed"."""
    assert review(news=said(halt="unknown", release="unknown"))["verdict"] == "GO"     # active quote, calendar covers today
    stale = copy.deepcopy(CFG)
    stale["calendar"]["covered_through"] = "2026-12-21"
    v = review(news=said(release="unknown"), cfg=stale)
    assert v["verdict"] == "NO" and any("release" in p for p in v["problems"])
    assert review(news=GOOD, cfg=stale)["verdict"] == "GO"                              # looked up on the web instead


def test_unsure_news_is_worth_one_more_try():
    assert review(news=said(offering="unknown"))["unlucky"] is True
    assert review(news=said(offering="found"))["unlucky"] is False


def feed(monkeypatch, **rows):
    def get(self, count):
        return [{"content": {"pubDate": at, "title": "x"}} for at in rows.get(self.t, [])]
    monkeypatch.setattr(data.yf, "Ticker", type("T", (), {"__init__": lambda s, t: setattr(s, "t", t), "get_news": get}))


def test_headlines_from_the_future_are_not_coverage(monkeypatch):
    feed(monkeypatch, TQQQ=["2026-12-28T15:00:00Z"], QQQ=["2026-12-28T15:00:00Z"])
    assert data.headlines(["TQQQ", "QQQ"], NOW) is None


def test_a_quiet_stock_is_told_apart_from_an_outage(monkeypatch):
    feed(monkeypatch, TQQQ=["2026-12-01T15:00:00Z"], QQQ=[])
    got = data.headlines(["TQQQ", "QQQ"], NOW)
    assert (got["reached"], got["failed"], got["rows"]) == (["TQQQ"], ["QQQ"], [])


def searched(*queries):
    """What run_claude reports: the searches that really ran and came back."""
    return dict(GOOD, news_source="web search only" if queries else "none", searches=list(queries))


@pytest.mark.parametrize("got,queries,want", [
    (None, ["weather in Paris"], "NO"), (None, ["TQQQ QQQ news halt"], "GO"), (None, ["news on TQQQQ and QQQQ"], "NO"),
    (heads("TQQQ", "QQQ"), [], "GO"),
    (heads("TQQQ", failed=["QQQ"]), [], "NO"), (heads("TQQQ", failed=["QQQ"]), ["TQQQ news"], "NO"),
    (heads("TQQQ", failed=["QQQ"]), ["QQQ news today"], "GO"),
    (heads("TQQQ", "QQQ", QQQ="2026-12-22 08:00"), [], "NO"), (heads("TQQQ", "QQQ", QQQ="2026-12-22 08:00"), ["QQQ news"], "GO")])
def test_only_a_search_about_this_stock_fills_a_gap(monkeypatch, got, queries, want):
    monkeypatch.setattr(data, "headlines", lambda t, now: got)
    assert review(news=searched(*queries))["verdict"] == want


def test_a_gap_is_searched_once_more_before_giving_up(monkeypatch):
    monkeypatch.setattr(data, "headlines", lambda t, now: None)
    answers, prompts = [searched("weather"), searched("TQQQ and QQQ news")], []

    def run(prompt, *a, **k):
        if "News and catalyst" in prompt:
            prompts.append(prompt)
            return answers.pop(0)
        return {"verdict": "GO"}
    v = agents.review(CFG, "TQQQ", "scalp", "", NOW, runner=run, book={"position": []}, grader=lambda *a: dict(GRADE, quote=dict(bid=50.0, ask=50.01, time=NOW.isoformat())))
    assert v["verdict"] == "GO" and len(prompts) == 2 and "QQQ" in prompts[1].split("Not covered yet")[1]


def test_searches_are_read_from_the_tool_calls_not_the_model(monkeypatch):
    lines = [dict(type="assistant", message=dict(content=[dict(type="tool_use", id="1", name="WebSearch", input=dict(query="TQQQ halt"))])),
             dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="1", content="nothing found")])),
             dict(type="assistant", message=dict(content=[dict(type="tool_use", id="2", name="WebSearch", input=dict(query="QQQ"))])),
             dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="2", content="err", is_error=True)])),
             dict(type="result", result='{"searches": ["QQQ news"], "blocks": []}', is_error=False)]

    class Out:
        returncode, stderr, stdout = 0, "", "\n".join(json.dumps(x) for x in lines)
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: Out())
    assert agents.run_claude("x", agents.NEWS_READ, builtin="WebSearch")["searches"] == ["TQQQ halt"]


def test_no_prompt_asks_a_model_for_arithmetic_and_thresholds_are_real():
    assert "recompute" not in agents.BASE.lower()
    p = agents.orchestrator_prompt("TQQQ", "scalp", NOW, dict(GRADE), GOOD, {}, [], 9, CFG)
    assert "score >= 9" in p and "a 7 up to an 8" not in p


def test_the_calendar_warns_before_it_runs_out():
    assert agents.calendar_gap(CFG, dt.date(2026, 12, 28)) == ""
    assert "2027-01-31" in agents.calendar_gap(CFG, dt.date(2027, 1, 25))
    assert agents.calendar_covered(CFG, dt.date(2027, 1, 31)) and not agents.calendar_covered(CFG, dt.date(2027, 2, 1))
    assert not agents.calendar_covered({"calendar": {"events": []}}, dt.date(2026, 12, 28))


def test_an_answer_that_used_a_tool_it_was_not_given_is_thrown_away(monkeypatch):
    def lines(tool, error=False):
        return "\n".join(json.dumps(x) for x in [
            dict(type="assistant", message=dict(content=[dict(type="tool_use", id="1", name=tool, input={})])),
            dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="1", content="done", is_error=error)])),
            dict(type="result", result="{}", is_error=False)])

    def answer(text):
        monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: type("Out", (), dict(returncode=0, stderr="", stdout=text)))
        return agents.call_claude("x", agents.NEWS_READ, builtin="WebSearch")
    for tool in ("Bash", agents.RH + "a_new_tool_nobody_listed"):
        with pytest.raises(RuntimeError, match="wasn't given"):
            answer(lines(tool))
        assert answer(lines(tool, error=True))                       # refused, as it should be
    assert answer(lines("WebSearch"))
