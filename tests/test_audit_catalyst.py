"""Audit step 4: a catalyst swing needs a sourced date inside the hold and no earnings before the exit.
On Thursday Dec 24, 2026 the 7-trading-day exit is Jan 6 (two holidays). The dated tests failed on c12b20f."""
import copy
import datetime as dt

import pytest

import agents
import data
import settings
from tests.test_safety import CFG, NEWS, NOW, heads, lane2, review

DEC24 = dt.datetime(2026, 12, 24, 10, 5, tzinfo=NOW.tzinfo)
EVENT = dict(NEWS, catalyst="Investor day", catalyst_date="2026-12-29", catalyst_source="Company press release, Dec 14",
             earnings_date="2027-02-10")


@pytest.fixture(autouse=True)
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)


def swing(news=EVENT, now=DEC24, cfg=CFG, **grade):
    return review(lane="catalyst", ticker="AAPL", news=news, now=now, cfg=cfg, verifier=lane2(**grade))


def test_control_a_sourced_event_inside_the_hold_is_a_go():
    v = swing()
    assert v["verdict"] == "GO" and v["evidence_id"].startswith("event-")
    assert next(c for c in v["verifier"]["checks"] if c["name"] == "Catalyst")["value"].startswith("Investor day, 2026-12-29")


@pytest.mark.parametrize("day", ["2026-12-18", None, "2027-06-03", "by year end", "2026-12", "late December 2026", "2026-12-29 or later",
                                 "2026-02-30", "2027-01-07"])
def test_a_past_vague_or_far_event_is_watch_only(day):
    v = swing(dict(EVENT, catalyst_date=day))
    assert v["verdict"] == "NO" and any(p.startswith("watch only") for p in v["problems"])


@pytest.mark.parametrize("day,want", [("2026-12-24", "GO"), ("2027-01-06", "GO")])
def test_the_window_runs_from_today_through_the_exit_day(day, want):
    assert swing(dict(EVENT, catalyst_date=day))["verdict"] == want


@pytest.mark.parametrize("source", [None, "", "unknown", "n/a"])
def test_an_event_without_a_source_is_watch_only(source):
    assert swing(dict(EVENT, catalyst_source=source))["verdict"] == "NO"


@pytest.mark.parametrize("day,want", [("2027-01-04", "NO"), ("2027-01-06", "NO"), ("2027-01-07", "GO")])
def test_earnings_must_come_after_the_projected_exit(day, want):
    v = swing(dict(EVENT, earnings_date=day))
    assert v["verdict"] == want
    if want == "NO":
        assert any("2027-01-06" in p for p in v["problems"])


def test_lane_2_has_its_own_minimum_score():
    assert CFG["catalyst"]["min_score"] == 8
    cfg = copy.deepcopy(CFG)
    cfg["pullback"]["min_score"] = 10                                    # used to move lane 2 as well
    one_off = lane2()
    one_off["checks"] = [dict(c, **{"pass": c["name"] != "OBV"}) for c in one_off["checks"]]
    assert review(lane="catalyst", ticker="AAPL", news=EVENT, now=DEC24, cfg=cfg, verifier=one_off)["verdict"] == "GO"
    cfg["catalyst"]["min_score"] = 0
    assert any("[catalyst] min_score" in p for p in settings.problems(cfg))


def test_the_same_headlines_give_the_same_answer(monkeypatch):
    """Dec 23, 2026: AMGN went from NO to GO between two runs on the same news."""
    rows = [dict(ticker="AAPL", time="2026-12-24 08:00", title="Investor day set for Dec 29", source="X")]
    monkeypatch.setattr(data, "headlines", lambda t, now: heads("AAPL", rows=rows))
    first = swing()
    again = swing(dict(EVENT, catalyst="Analyst event", catalyst_date=None, sentiment="negative"))
    assert again["verdict"] == first["verdict"] == "GO" and again["evidence_id"] == first["evidence_id"]
    assert swing(dict(EVENT, blocks=[{"type": "offering", "detail": "x"}]))["verdict"] == "NO"     # dangers are never remembered away
    rows = rows + [dict(rows[0], title="Investor day postponed")]
    assert swing(dict(EVENT, catalyst_date=None))["verdict"] == "NO"                               # new headlines: judged again


def test_a_poor_reply_is_not_remembered(monkeypatch):
    rows = [dict(ticker="AAPL", time="2026-12-24 08:00", title="t", source="X")]
    monkeypatch.setattr(data, "headlines", lambda t, now: heads("AAPL", rows=rows))
    assert swing({"blocks": []})["verdict"] == "NO"
    assert swing()["verdict"] == "GO"
