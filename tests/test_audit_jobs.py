"""Audit steps 14 to 16: jobs that notice a failed push, a scanner that says when it has gone blind, and reports that keep
sent tickets, unsent reviews and real fills apart. Each test failed on 5babebb unless named a control."""
import datetime as dt
import json
import threading
import time

import pandas as pd
import pytest

import agents
import alerts
import daily_jobs
import data
import desk_stats
import positions as pos
import scanner
import scorecard
import signals
from tests.test_agents import HEARTBEAT
from tests.test_autostart import CFG, CT, run_day
from tests.test_scorecard import bars

NOW = dt.datetime(2026, 12, 22, 10, 0, tzinfo=CT)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(pos, "PATH", tmp_path / "positions.toml")
    real = pos.load
    monkeypatch.setattr(pos, "load", lambda path=None: real(path or tmp_path / "positions.toml"))
    return tmp_path


def make(desk, monkeypatch, answers=()):
    """A scanner whose pushes get these answers, then True."""
    got, answers = [], list(answers)
    monkeypatch.setattr(alerts, "push", lambda cfg, title, *a, **k: got.append(title) or (answers.pop(0) if answers else True))
    s = scanner.Scanner(CFG, done_path=desk / "done.txt")
    s.done = scanner.DoneToday(desk / "done.txt", NOW.date())
    return s, got


# ---------- step 14 ----------
def test_a_job_whose_push_failed_is_tried_again(tmp_path, monkeypatch):
    ran, pushes, _ = run_day(tmp_path, monkeypatch, morning_job=lambda clock, n: n >= 3)
    assert [j for j, _ in ran].count("morning_job") == 3 and not [p for p in pushes if "failed" in p]


def test_a_push_that_arrives_on_a_later_try_was_not_missed(tmp_path):
    p = tmp_path / "alerts.jsonl"
    row = lambda title, **k: json.dumps(dict(time=NOW.isoformat(), title=title, body="b", **k)) + "\n"
    p.write_text(row("A", sent=False) * 2 + row("B", sent=False) + row("A"))
    assert [a["title"] for a in alerts.missed(p, NOW.date())] == ["B"]


def test_a_restarted_scanner_gets_a_few_minutes_before_it_is_called_blind():
    late = NOW.replace(hour=11)
    assert scanner.health_problems({}, late, CFG) and not scanner.health_problems({}, late, CFG, late - dt.timedelta(minutes=3))


def test_every_job_reports_its_push(desk, monkeypatch):
    monkeypatch.setattr(daily_jobs, "morning_lists", lambda *a: (["UPS 1"], []))
    monkeypatch.setattr(agents, "market_brief", lambda *a: ("Brief", "b", []))
    s, got = make(desk, monkeypatch, [False, False, True, True])
    monkeypatch.setattr(scanner, "HERE", desk)
    (desk / "logs").mkdir()
    assert not s._safe(s.morning_job, NOW) and not s._safe(s.brief_job, NOW)
    assert s._safe(s.morning_job, NOW) and s._safe(s.brief_job, NOW) and len(got) == 4
    assert s._safe(s.morning_job, NOW) and len(got) == 4                              # it arrived: not sent twice


def test_a_retry_does_not_pay_for_the_same_answer_twice(desk, monkeypatch):
    asked = []
    monkeypatch.setattr(agents, "market_brief", lambda *a: asked.append(1) or ("Brief", "b", []))
    monkeypatch.setattr(scanner, "HERE", desk)
    (desk / "logs").mkdir()
    s, got = make(desk, monkeypatch, [False])
    s._safe(s.brief_job, NOW)
    s2, _ = make(desk, monkeypatch)                                                    # even after a restart
    assert s2._safe(s2.brief_job, NOW) and len(asked) == 1


def hold(desk, stop=49.5):
    pos.add("TQQQ", "scalp", 100, 50, stop, 60, opened="2026-12-22", path=desk / "positions.toml")


def test_an_alert_on_a_position_is_sent_until_it_arrives_then_never_again(desk, monkeypatch):
    hold(desk)
    monkeypatch.setattr(data, "get_last_prices", lambda t: {"TQQQ": 49.55})
    monkeypatch.setattr(data, "get_daily", lambda *a, **k: {})
    s, got = make(desk, monkeypatch, [False])
    for _ in range(3):
        s.monitor_job(NOW)
    assert got == ["TQQQ near stop 49.50"] * 2
    s2, again = make(desk, monkeypatch)
    s2.monitor_job(NOW)
    assert again == []


@pytest.mark.parametrize("prices", [{}, data.Prices({"TQQQ": 50.0}, {"TQQQ": NOW - dt.timedelta(minutes=40)}) if hasattr(data, "Prices") else None])
def test_a_position_without_a_fresh_price_is_said_out_loud_once(prices, desk, monkeypatch):
    hold(desk)
    monkeypatch.setattr(data, "get_last_prices", lambda t: prices)
    monkeypatch.setattr(data, "get_daily", lambda *a, **k: {})
    s, got = make(desk, monkeypatch)
    for i in range(5):
        s.monitor_job(NOW + dt.timedelta(minutes=5 * i))
    assert got == ["No fresh price for TQQQ"]


def test_a_slow_list_download_cannot_hold_up_prices_you_need(monkeypatch):
    let_go = threading.Event()

    def history(args):
        if args[1] == "1d":
            let_go.wait(5)
        idx = pd.DatetimeIndex([pd.Timestamp("2026-12-22 10:00", tz=CT)])
        return pd.DataFrame({k: [1.0] for k in ("Open", "High", "Low", "Close", "Volume")}, index=idx)
    monkeypatch.setattr(data, "_history", history)
    t = threading.Thread(target=data.get_bars, args=([f"A{i}" for i in range(20)], "1d"))
    t.start()
    t0 = time.monotonic()
    got = data.get_last_prices(["TQQQ"])
    took = time.monotonic() - t0
    let_go.set(), t.join()
    assert got == {"TQQQ": 1.0} and took < 2 and got.at["TQQQ"].hour == 10


def test_a_download_that_never_ends_is_given_up(monkeypatch):
    let_go = threading.Event()
    monkeypatch.setattr(data, "_history", lambda a: let_go.wait(5) and None)
    t0 = time.monotonic()
    assert data.get_bars(["TQQQ"], timeout=0.2) == {} and time.monotonic() - t0 < 2
    let_go.set()


def test_slow_lists_do_not_stop_monitoring_or_the_flatten_reminder(tmp_path, monkeypatch):
    """The morning list used to run in the main loop, so what you hold went unwatched while it downloaded."""
    background = []
    real = scanner.Scanner._job
    monkeypatch.setattr(scanner.Scanner, "_job", lambda self, now, name, at, fn, background_=False, background=False:
                        (background_ or background) and bg.append(name) or real(self, now, name, at, fn, background))
    bg = background
    _, pushes, _ = run_day(tmp_path, monkeypatch)
    assert {"morning", "brief", "ideas"} <= set(bg) and any(x.startswith("pullback") for x in bg)
    assert sum(p.startswith("Flatten") for p in pushes) == 1


def health(**ages):
    return {k: (NOW - dt.timedelta(minutes=m)).isoformat() for k, m in ages.items()}


def test_a_loop_that_runs_but_sees_nothing_is_not_healthy():
    fine = health(scan=5, monitor=5, phone=1)
    cfg = dict(CFG, commands=dict(topic="x"))
    say = lambda h, now=NOW, c=cfg: scanner.health_problems(h, now, c)
    assert say(fine) == []
    assert "scan" in say(dict(fine, scan=health(x=40)["x"]))[0]
    assert "position" in say(dict(fine, monitor=health(x=40)["x"]))[0]
    assert "phone" in say(dict(fine, phone=health(x=40)["x"]))[0] and say(dict(fine, phone=""), c=dict(CFG, commands={})) == []
    assert say({}, NOW.replace(hour=8, minute=36)) == []                                # nothing is due yet
    assert say({}, dt.datetime(2026, 12, 25, 10, 0, tzinfo=CT)) == []                   # closed
    assert say({}, dt.datetime(2026, 12, 24, 12, 30, tzinfo=CT)) == []                  # after a half day


def test_the_outside_alarm_hears_about_a_blind_scanner(monkeypatch):
    urls = []
    monkeypatch.setattr(alerts.urllib.request, "urlopen", lambda url, timeout: urls.append(url) or __import__("io").BytesIO(b""))
    monkeypatch.setattr(threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda s: target()})())
    cfg = {"heartbeat": {"url": "https://hc.example/abc"}}
    HEARTBEAT(cfg), HEARTBEAT(cfg, ["no scan"])
    assert urls == ["https://hc.example/abc", "https://hc.example/abc/fail"]


# ---------- step 15 ----------
def verdict(rid="r1", v="GO", lane="scalp", at="2026-12-22T09:56:00-06:00", **k):
    return dict(dict(time=at, sent_at=at, ticker="TQQQ", lane=lane, verdict=v, score=8, review_id=rid,
                     ticket=dict(entry=100, stop=99, target=101.2), verifier={}), **k)


def files(tmp_path, *vs, sent=()):
    (tmp_path / "verdicts.jsonl").write_text("".join(json.dumps(v) + "\n" for v in vs))
    (tmp_path / "sent.jsonl").write_text("".join(json.dumps(dict(review_id=r, sent_at="2026-12-22T09:56:20-06:00")) + "\n" for r in sent))
    return dict(path=tmp_path / "scorecard.json", verdicts_path=tmp_path / "verdicts.jsonl")


WIN = bars([(101.5, 99.9, 101)] * 60, "2026-12-22 10:00", "5min").assign(volume=1.0)


def test_two_reviews_at_the_same_second_stay_apart_and_only_one_was_sent(tmp_path):
    res = scorecard.update(CFG, fetch=lambda *a: WIN, **files(tmp_path, verdict("r1"), verdict("r2"), sent=["r1"]))
    assert set(res) == {"r1", "r2"} and (res["r1"]["sent"], res["r2"]["sent"]) == (True, False)
    s = scorecard.summary(res)
    assert s["SENT"]["n"] == 1 and s["GO"]["n"] == 2 and res["r1"]["accepted_at"].startswith("2026-12-22T09:56:20")
    assert "Tickets that reached you: 1" in scorecard.text(s)


def test_a_lost_first_bar_is_unknown_and_looked_at_again(tmp_path):
    f = files(tmp_path, verdict())
    assert scorecard.update(CFG, fetch=lambda *a: WIN.iloc[1:], **f)["r1"]["outcome"] == "no data"
    assert scorecard.update(CFG, fetch=lambda *a: WIN, **f)["r1"]["outcome"] != "no data"


def test_a_gap_through_the_stop_costs_what_it_costs():
    b = bars([(98, 96, 97)], "2026-12-23", "B")
    assert scorecard.replay(100, 99, 102, b) == ("stop", 97, -3.0)
    assert scorecard.METHOD == 5


def test_a_review_without_levels_is_counted_and_older_results_are_kept(tmp_path):
    f = files(tmp_path, verdict(v="NO", ticket=None))
    f["path"].write_text(json.dumps({"old": {"method": 4, "outcome": "stop", "verdict": "GO", "r": -1.0}}))
    res = scorecard.update(CFG, fetch=lambda *a: WIN, **f)
    assert res["r1"]["outcome"] == "no levels" and scorecard.summary(res)["NO"]["no_levels"] == 1
    assert "old" not in res and "old" in json.loads((tmp_path / "scorecard-method4.json").read_text())


def test_the_report_splits_lanes_and_versions_and_adds_up(tmp_path):
    vs = [verdict("a", review_version="review-1"), verdict("b", lane="catalyst", review_version="review-2"), verdict("c", v="NO", review_version="review-2")]
    res = scorecard.update(CFG, fetch=lambda *a: WIN, **files(tmp_path, *vs, sent=["a"]))
    text = scorecard.report(res)
    assert all(x in text for x in ("scalp", "catalyst", "review-1", "review-2"))
    s = scorecard.summary(res)
    parts = ("n", "open", "no_fill", "no_data", "no_levels")
    assert sum(s[k][p] for k in ("GO", "NO") for p in parts) == 3


# ---------- step 16 ----------
def test_a_review_says_what_python_alone_would_have_said():
    from tests.test_safety import NEWS, review
    assert review()["python_says"] == "GO"
    v = review(final={"verdict": "NO", "rule_broken": "halt", "reason": "halted"})
    assert (v["verdict"], v["model_says"], v["python_says"]) == ("NO", "NO", "GO")
    assert review(news=dict(NEWS, blocks=[{"type": "halt"}]))["python_says"] == "NO"


def test_the_final_models_own_nos_are_listed(tmp_path):
    vs = [verdict("a", python_says="GO", model_says="GO"), verdict("b", v="NO", python_says="GO", model_says="NO", rule_broken="halt", reason="It says halted"),
          verdict("c", v="NO", python_says="NO", model_says="NO"), verdict("d")]
    text = desk_stats.model_report(vs)
    assert "3 reviews" in text and "stopped 1" in text and "TQQQ" in text and "halt" in text and "It says halted" in text


FILL = dict(date="2026-12-22", time="09:57:30", action="opened", ticker="TQQQ", lane="scalp", shares=80, entry=100.02, stop=99, target=101.2,
            opened="2026-12-22", signal="s1", plan_ask=100.0, plan_entry=100.05, id="p1", review="r1")


def test_the_execution_report_measures_real_fills_and_leaves_the_rest_unknown():
    quote = dict(bid=99.99, ask=100.0, time="2026-12-22T09:55:50-06:00")
    v = verdict(ticket=dict(entry=100.05, stop=99, target=101.2, shares=100, risk=50), verifier=dict(quote=quote))
    sold = dict(FILL, action="closed", exit=101.0, pnl=78.4, r=0.96)
    text = desk_stats.execution([v, verdict("r9")], {"r1": "2026-12-22T09:56:20-06:00", "r9": "2026-12-22T09:56:20-06:00"},
                                [FILL, dict(FILL, id="p2", ticker="UPS", signal="own", review=None, plan_ask=None)], [sold])
    for part in ("Tickets sent: 2", "bought: 1", "never bought: 1", "your own ideas: 1", "80 of 100", "+2.0c vs the ask", "-3.0c vs the limit",
                 "70s after the ticket", "spread 1.0c", "quote 30s old", "exit costs: unknown"):
        assert part in text, (part, text)
    assert "slippage: unknown" in desk_stats.execution([v], {"r1": "2026-12-22T09:56:20-06:00"}, [], [])


def test_a_fill_remembers_which_review_it_came_from():
    assert signals.plan_fields(verdict(review_version="review-1"))["review"] == "r1"
    assert signals.plan_fields(verdict(review_version="review-1"))["review_version"] == "review-1"


def test_neighbouring_days_are_also_tested_as_blocks():
    import scalp_backtest as sb
    from tests.test_research import rec
    rows = []
    for i, d in enumerate(pd.bdate_range("2026-10-01", periods=40)):
        r = list(rec("TQQQ", "10:00"))
        r[1] = r[10] = pd.Timestamp(f"{d.date()} 10:00", tz=CT)
        r[8] = 1.0 if i < 20 else -1.0                                                  # good and bad days come in runs
        rows.append(r)
    trades = sb.pick(pd.DataFrame(rows, columns=sb.RECORD_COLS), lambda x: True)
    s, b = sb.stats(trades, 1, {}), sb.block_range(trades, 1)
    assert b["low"] < s["low"] and b["high"] > s["high"] and b["block_days"] == 5


def test_a_few_setups_the_first_pass_rejected_are_kept_for_comparison(tmp_path):
    class R:
        score, price, musts, grades = 4, 50.0, [("VWAP", False, "")], []

        def __init__(self, t):
            self.ticker = t
    kept = sum(bool(signals.sample_reject(CFG, R(f"T{i}"), NOW, tmp_path / "rejects.jsonl")) for i in range(1000))
    assert 5 <= kept <= 45 and len((tmp_path / "rejects.jsonl").read_text().splitlines()) == kept
    assert signals.sample_reject(CFG, R("T1"), NOW, tmp_path / "x") == signals.sample_reject(CFG, R("T1"), NOW, tmp_path / "x")
