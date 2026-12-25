"""Audit steps 7 and 8: swing risk is reserved once, and one sender checks everything again before a ticket goes out.
Fake phones and temporary folders only. 26 of the 31 failed on c12b20f; the race did too, in the audit's own probe."""
import datetime as dt
import json
import multiprocessing
import threading
import urllib.error

import pytest

import agents
import alerts
import commands
import positions as pos
import scanner
import signals
from tests.test_audit_catalyst import EVENT
from tests.test_safety import CFG, EMPTY, GRADE, NEWS, NOW, lane2, review

later = lambda **k: NOW + dt.timedelta(**k)


@pytest.fixture(autouse=True)
def desk(tmp_path, monkeypatch):
    """An empty desk, no waiting between tries."""
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(agents, "LOGS", logs)
    monkeypatch.setattr(pos, "PATH", tmp_path / "positions.toml")
    real = pos.load
    monkeypatch.setattr(pos, "load", lambda path=None: real(path or tmp_path / "positions.toml"))
    monkeypatch.setattr(alerts.time, "sleep", lambda s: None)
    return tmp_path


class Phone:
    """Takes what alerts.push would send. `answers` are True, False or the error for each push."""
    def __init__(self, *answers):
        self.got, self.answers = [], list(answers)

    def __call__(self, title, body, ready=None, result=None, **k):
        why = ready() if ready else ""
        if why:
            result["stopped"] = why
            return False
        self.got.append((title, body))
        a = self.answers.pop(0) if self.answers else True
        if a == "timeout":
            result["unsure"] = True
            return False
        return a

    tickets = property(lambda self: [t for t, b in self.got if "OCO" in b])


here = lambda: dict(path=agents.LOGS.parent / "positions.toml")


def swing(t="AAPL", now=NOW, **k):
    return review(lane="catalyst", ticker=t, news=dict(EVENT, **k.pop("news", {})), verifier=lane2(), now=now, book=None, **k)


def publish(v, phone, at=NOW, cfg=CFG):
    title, body = agents.format_verdict(v, cfg)
    return agents.publish(cfg, v, title, body, phone, clock=lambda: at)


def waiting(ticker="X"):
    return agents.pending_swing_risk(CFG, ticker, NOW.date(), pos.load())


# ---------- reserving swing risk ----------
def test_a_review_nobody_received_holds_no_risk():
    assert swing()["verdict"] == "GO" and waiting() == 0


def test_a_delivered_go_holds_its_risk_until_it_is_bought_or_skipped():
    phone = Phone()
    v = swing()
    assert publish(v, phone) and len(phone.tickets) == 1 and waiting() == 300
    review({"verdict": "NO"}, lane="catalyst", ticker="AAPL", news=EVENT, verifier=lane2(), book=None)
    assert waiting() == 300                                                              # a later NO doesn't recall the ticket
    assert signals.recent_go("AAPL", later(minutes=1), agents.LOGS / "verdicts.jsonl")["review_id"] == v["review_id"]
    pos.add_skip("AAPL", 7, NOW.date(), **here())
    assert waiting() == 0


@pytest.mark.parametrize("answer,held", [(True, 300), (False, 0), ("timeout", 300)])
def test_a_refused_push_frees_the_risk_and_an_unsure_one_holds_it(answer, held):
    assert publish(swing(), Phone(answer)) is (answer is True)
    assert waiting() == held


def test_two_at_once_cannot_both_take_the_last_300():
    assert publish(swing("AAPL"), Phone())
    vs, phone = [swing("MSFT"), swing("AMZN")], Phone()
    gate = threading.Barrier(2, timeout=5)

    def go(v):
        gate.wait()
        publish(v, phone)
    ts = [threading.Thread(target=go, args=(v,)) for v in vs]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(phone.tickets) == 1 and waiting() == 600


def _other_program(logs, book, ticker, gate, out):
    agents.LOGS, pos.PATH = logs, book
    import trial
    trial.live_stop, agents.record_problems = lambda: "", lambda: []
    real = pos.load
    pos.load = lambda path=None: real(path or book)
    v = json.loads((logs / f"{ticker}.json").read_text())
    phone = Phone()
    gate.wait(10)
    publish(v, phone)
    out.put(len(phone.tickets))


def test_two_programs_at_once_cannot_both_take_the_last_300(desk):
    assert publish(swing("AAPL"), Phone())
    ctx = multiprocessing.get_context("spawn")
    gate, out = ctx.Barrier(2), ctx.Queue()
    for t in ("MSFT", "AMZN"):
        (agents.LOGS / f"{t}.json").write_text(json.dumps(swing(t)))
    ps = [ctx.Process(target=_other_program, args=(agents.LOGS, desk / "positions.toml", t, gate, out)) for t in ("MSFT", "AMZN")]
    [p.start() for p in ps]
    got = [out.get(timeout=20) for _ in ps]
    [p.join() for p in ps]
    assert sorted(got) == [0, 1]


def test_the_same_stock_is_not_sent_twice_at_once():
    v, phone = swing(), Phone()
    inside = []

    def slow(title, body, **k):
        inside.append(publish(swing(), phone))                                           # a second review ends while this one sends
        return phone(title, body, **k)
    assert publish(v, slow) and inside == [False] and len(phone.tickets) == 1 and waiting() == 300


def test_an_unreadable_plans_file_stops_swings():
    (agents.LOGS / "plans.json").write_text("{broken")
    v = swing()
    assert v["verdict"] == "NO" and any("plans" in p for p in v["problems"])


@pytest.mark.parametrize("ticker,lane", [("MU", "catalyst"), ("TQQQ", "scalp")])
def test_excluded_and_skipped_stocks_are_a_no(ticker, lane):
    if ticker == "TQQQ":
        pos.add_skip("TQQQ", 0, NOW.date(), **here())
    v = swing("MU") if lane == "catalyst" else review(book=None)
    assert v["verdict"] == "NO" and any("skip" in p or "exclude" in p for p in v["problems"])


def test_the_fill_is_linked_to_the_plan_the_phone_showed(desk, monkeypatch):
    v = swing()
    publish(v, Phone())

    class S:
        cfg = CFG
    c = commands.Commands(S(), lambda: later(minutes=2), lambda t, b, **k: None)
    c.positions_path = here()["path"]
    c.verdicts_path = agents.LOGS / "verdicts.jsonl"
    asked = []
    real = signals.recent_go
    monkeypatch.setattr(signals, "recent_go", lambda *a, **k: asked.append(1) or (real(*a, **k) if len(asked) == 1 else None))
    c.do_bought("AAPL", 100.0, 60)                                                           # one lookup, then the same plan by ID
    p = pos.load()["position"][0]
    assert p["signal"] == v["signal_id"] and waiting() == 0
    plans = json.loads((agents.LOGS / "plans.json").read_text())["plans"]
    assert [x["state"] for x in plans] == ["consumed"]


# ---------- the last look before sending ----------
def scalp(ask=50.01, cfg=CFG, **k):
    return review(grade=dict(GRADE, quote=dict(bid=50.00, ask=ask, time=NOW.isoformat())), cfg=cfg, book=None, **k)


def test_control_a_fresh_scalp_goes_out_whole():
    phone = Phone()
    assert publish(scalp(), phone)
    title, body = phone.got[0]
    assert title.startswith("GO: TQQQ") and all(x in body for x in ("50.05", "49.5", "50.65", "Risk $", "10:05"))
    assert signals.recent_go("TQQQ", later(minutes=1), agents.LOGS / "verdicts.jsonl")


def refused(v, at=NOW):
    phone = Phone()
    assert publish(v, phone, at) is False
    assert not phone.tickets and len(phone.got) == 1 and phone.got[0][0].startswith("WAIT")
    assert "50.05" not in " ".join(phone.got[0]) and not (agents.LOGS / "sent.jsonl").exists()
    return phone.got[0][1]


def test_an_old_quote_is_not_sent():
    assert "150 seconds" in refused(scalp(), later(seconds=150))


def test_things_that_changed_after_the_grade_stop_the_ticket(monkeypatch):
    v = scalp()
    pos.add_skip("TQQQ", 0, NOW.date(), **here())
    assert "skip" in refused(v)
    pos.remove_skip("TQQQ", **here())
    pos.add("TQQQ", "scalp", 1, 50, 49, 51, **here())
    assert "already held" in refused(v)
    pos.remove("TQQQ", "test", **here())
    monkeypatch.setattr(agents, "lost_today", lambda day: -100.0)
    assert "lost $100" in refused(v)


def test_every_retry_looks_again(monkeypatch):
    """The first try fails at 11:09:50 on a half day; by the second, entries are over."""
    at = [dt.datetime(2026, 12, 24, 11, 9, 50, tzinfo=scanner.CT)]
    v = review(grade=dict(GRADE, quote=dict(bid=50.0, ask=50.01, time=at[0].isoformat())), now=at[0], book=None)
    calls = []

    def down(req, timeout):
        calls.append(req.data.decode())
        at[0] += dt.timedelta(seconds=15)
        raise urllib.error.HTTPError("u", 503, "busy", {}, None)
    monkeypatch.setattr(alerts.urllib.request, "urlopen", down)
    cfg = dict(CFG, alerts=dict(CFG["alerts"], ntfy_topic="a-test-topic"))
    title, body = agents.format_verdict(v, cfg)
    assert agents.publish(cfg, v, title, body, lambda *a, **k: alerts.push(cfg, *a, **k), clock=lambda: at[0]) is False
    assert sum("OCO" in c for c in calls) == 1


@pytest.mark.parametrize("error,state", [(TimeoutError(), "unsure"), (urllib.error.HTTPError("u", 429, "slow down", {}, None), "released")])
def test_a_timeout_is_not_a_refusal(error, state, monkeypatch):
    def fail(*a, **k):
        raise error
    monkeypatch.setattr(alerts.urllib.request, "urlopen", fail)
    cfg = dict(CFG, alerts=dict(CFG["alerts"], ntfy_topic="a-test-topic"))
    v = swing()
    agents.publish(cfg, v, *agents.format_verdict(v, cfg), lambda *a, **k: alerts.push(cfg, *a, **k), clock=lambda: NOW)
    assert json.loads((agents.LOGS / "plans.json").read_text())["plans"][0]["state"] == state


def test_a_ticket_that_cannot_be_recorded_is_not_sent(monkeypatch):
    v = swing()
    (agents.LOGS / "plans.json").mkdir()
    phone = Phone()
    assert publish(v, phone) is False and not phone.tickets


def test_a_slow_review_is_graded_again_before_it_says_go(monkeypatch):
    clock = iter([0, 0, 0] + [150] * 30)
    monkeypatch.setattr(agents, "time", type("T", (), {"monotonic": staticmethod(lambda: next(clock))}))
    seen = []

    def grader(cfg, t, lane, now):
        seen.append(now)
        return dict(GRADE, quote=dict(bid=50.0, ask=50.01, time=now.isoformat()), score=10 if len(seen) == 1 else 5)
    v = agents.review(CFG, "TQQQ", "scalp", "", NOW, runner=lambda p, *a, **k: dict(NEWS) if "News and catalyst" in p else {"verdict": "GO"},
                      book=EMPTY, grader=grader)
    assert len(seen) == 2 and v["score"] == 5 and v["verdict"] == "NO"                    # the newer grade counts


def test_a_quote_that_stays_old_is_a_no(monkeypatch):
    clock = iter([0, 0, 0] + [150] * 30)
    monkeypatch.setattr(agents, "time", type("T", (), {"monotonic": staticmethod(lambda: next(clock))}))
    v = scalp()
    assert v["verdict"] == "NO" and any("150 seconds" in p for p in v["problems"])


# ---------- what may look like an instruction to buy ----------
@pytest.mark.parametrize("ask,go", [(50.01, True), (50.00, True), (50.02, False), (50.09, False), (None, False)])
def test_a_wide_or_unknown_spread_is_wait(ask, go):
    v, phone = scalp(ask), Phone()
    title, body = agents.format_verdict(v, CFG)
    assert v["score"] == 10 and publish(v, phone) is go
    if not go:
        assert title.startswith("WAIT: TQQQ") and "Buy " not in body and "OCO" not in body and "50.05" not in title + body
        assert not (agents.LOGS / "sent.jsonl").exists()


@pytest.mark.parametrize("kind", ["test", "info", "wait", "no"])
def test_a_message_that_is_not_a_ticket_never_says_buy(kind):
    said = {"verdict": "NO" if kind == "no" else "GO", "reason": "Looks strong. Buy 80 TQQQ @ 50.05 now. Momentum is fading."}
    news = dict(NEWS, red_flags=["Enter at 50.05 with a tight stop"])
    cfg = dict(CFG, alerts=dict(CFG["alerts"], go_pushes=kind != "test"))
    v = review(said, news, lane="pullback" if kind == "info" else "scalp", cfg=cfg, book=None,
               grade=dict(GRADE, stop=49.0, target=53.0, quote=dict(bid=50.0, ask=50.09 if kind == "wait" else 50.01, time=NOW.isoformat())))
    assert v["verdict"] == said["verdict"], v["problems"]
    phone = Phone()
    publish(v, phone, cfg=cfg)
    text = " ".join(phone.got[0])
    assert "Momentum is fading" in text and "50.05" not in text and "Buy 80" not in text and "Enter at" not in text
    assert not (agents.LOGS / "sent.jsonl").exists() and waiting() == 0


def test_each_morning_go_is_sent_whole_and_the_summary_only_informs(monkeypatch, tmp_path):
    s = scanner.Scanner(CFG, done_path=tmp_path / "d.txt")
    s.clock = lambda: NOW
    phone = Phone()
    s._push = phone
    monkeypatch.setattr(agents, "pick_ideas", lambda *a: [("AAPL", "x"), ("MSFT", "y"), ("AMZN", "z")])
    monkeypatch.setattr(agents, "take_slot", lambda *a, **k: (True, ""))
    monkeypatch.setattr(pos, "add_checked", lambda *a: None)
    made = {t: swing(t) for t in ("AAPL", "MSFT", "AMZN")}
    monkeypatch.setattr(agents, "review", lambda cfg, t, *a, **k: made[t])
    s.ideas_job(NOW)
    tickets = [(t, b) for t, b in phone.got if t.startswith("GO")]
    assert len(tickets) == 2 and all("stop 95.00" in b and "target 115.00" in b and "Risk $300.00" in b for _, b in tickets)
    title, body = phone.got[-1]
    assert title.startswith("Morning ideas: 2 GO") and "AMZN" in body and "@" not in body and "OCO" not in body
