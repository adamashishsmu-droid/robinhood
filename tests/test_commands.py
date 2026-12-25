import datetime as dt
import io
import json
import threading

import pandas as pd

import commands
import scanner
import signals

CFG = scanner.load_cfg()
NOW = dt.datetime(2026, 12, 22, 13, 20, tzinfo=scanner.CT)


def test_parse_only_known_read_only_commands():
    assert commands.parse("Scan") == ("scan", ())
    assert commands.parse(" status ") == ("status", ())
    assert commands.parse("check soxl") == ("check", ("SOXL", None))
    assert commands.parse("check $UPS pullback") == ("check", ("UPS", "pullback"))
    for bad in ("", "buy SOXL", "sell all", "check SOXL now", "check TOOLONG", "check UPS swingy",
                "status please", "rm -rf /"):
        assert commands.parse(bad)[0] is None, bad


def test_check_limit(tmp_path):
    p = tmp_path / "u.json"
    cfg = {"commands": {"checks_per_day": 2}}
    assert commands.take_check(cfg, NOW.date(), p)[0]
    assert commands.take_check(cfg, NOW.date(), p)[0]
    assert commands.take_check(cfg, NOW.date(), p) == (False, 2, 2)
    assert commands.take_check(cfg, NOW.date() + dt.timedelta(days=1), p)[0]      # new day resets


class FakeScanner:
    cfg = CFG

    def scan(self, now, push=True):
        assert push is False                                           # phone scans never alert or hand off
        return []


def test_handle_dispatch_and_unknown(monkeypatch):
    pushes = []
    c = commands.Commands(FakeScanner(), lambda: NOW, lambda t, b, priority="default": pushes.append(t))
    c.handle("buy SOXL")                                               # ignored, no reply
    assert pushes == []
    c.handle("scan")
    assert pushes and pushes[0].startswith("Scan 1:20 CT")
    c.handle("help")                                                   # within 15 s: rate limited
    assert pushes[-1] == "Slow down"


def test_check_uses_phone_allowance(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "USAGE", tmp_path / "u.json")
    import agents
    seen = {}
    monkeypatch.setattr(agents, "review", lambda cfg, t, lane, note, now, **k: seen.update(t=t, lane=lane) or
                        {"ticker": t, "lane": lane, "verdict": "NO", "score": 7, "reason": "r", "ticket": None,
                         "problems": [], "verifier": {}, "news": {}})
    pushes = []
    c = commands.Commands(FakeScanner(), lambda: NOW, lambda t, b, priority="default": pushes.append(t))
    c.handle("check soxl")
    assert seen == {"t": "SOXL", "lane": "scalp"}                       # scalp list name -> scalp lane
    assert pushes[0].startswith("Checking SOXL scalp") and pushes[-1].startswith("NO: SOXL scalp")
    assert commands.checks_used(NOW.date(), tmp_path / "u.json") == 1


def test_listen_reads_stream_and_skips_keepalives():
    lines = [json.dumps({"event": "open"}), json.dumps({"event": "keepalive"}),
             json.dumps({"event": "message", "id": "a1", "message": "scan"}), "garbage"]
    got, stop = [], threading.Event()

    class Opener:
        calls = 0

        def open(self, req, timeout):
            Opener.calls += 1
            assert "/desk-cmd-x/json?since=" in req.full_url
            if Opener.calls > 1:
                stop.set()
                raise OSError("done")
            return io.BytesIO("\n".join(lines).encode())
    cfg = {"commands": {"topic": "desk-cmd-x"}, "alerts": {"ntfy_server": "https://ntfy.sh"}}
    commands.listen(cfg, got.append, stop=stop, opener=Opener(), sleep=lambda s: None)
    assert [m["message"] for m in got] == ["scan"]


def test_parse_bought_sold():
    assert commands.parse("bought SOXL 38.15") == ("bought", ("SOXL", 38.15))
    assert commands.parse("Bought soxl $38.15 60") == ("bought", ("SOXL", 38.15, 60))
    assert commands.parse("sold SOXL 38.61") == ("sold", ("SOXL", 38.61))
    assert commands.parse("sold SOXL 38.61 20") == ("sold", ("SOXL", 38.61, 20)) and commands.parse("more soxl 38.2 5") == ("more", ("SOXL", 38.2, 5))
    assert commands.parse("bought UPS 111.4 50 Catalyst") == ("bought", ("UPS", 111.4, 50, "catalyst"))
    for bad in ("bought SOXL", "bought SOXL abc", "sold SOXL 38.6 -5", "more SOXL 38.6", "bought SOXL 38.15 75 swingy", "bought SOXL 38.15 -5", "sold SOXL 0"):
        assert commands.parse(bad)[0] is None, bad


def _desk(tmp_path, verdicts=()):
    pushes = []
    c = commands.Commands(FakeScanner(), lambda: NOW, lambda t, b, priority="default": pushes.append((t, b)))
    c.positions_path = tmp_path / "positions.toml"
    c.verdicts_path = tmp_path / "verdicts.jsonl"
    c.verdicts_path.write_text("".join(json.dumps(v) + "\n" for v in verdicts))
    for v in verdicts:
        signals.mark_sent(v, tmp_path / "sent.jsonl", dt.datetime.fromisoformat(v["time"]))
    return c, pushes


GO = {"ticker": "SOXL", "lane": "scalp", "verdict": "GO", "time": "2026-12-22T13:10:01-06:00", "review_id": "r1",
      "ticket": {"shares": 75, "entry": 38.17, "stop": 37.51, "target": 38.63, "risk": 49.5}}


def test_bought_uses_go_ticket_then_sold_records_pnl(tmp_path):
    import positions as pos
    c, pushes = _desk(tmp_path, [GO])
    c.do_bought("SOXL", 38.15, 75)
    p = pos.load(c.positions_path)["position"][0]
    # stop kept from the ticket, target = fill x 1.012 = 38.6078 -> 38.61, shares as filled
    assert (p["shares"], p["entry"], p["stop"], p["target"], p["lane"]) == (75, 38.15, 37.51, 38.61, "scalp")
    title, body = pushes[-1]
    assert title == "Logged: bought 75 SOXL @ 38.15 (scalp)"
    assert "risk $48.00" in body and "target 38.61 / stop 37.51" in body      # (38.15-37.51) x 75 = 48.00
    c.do_sold("SOXL", 38.61)
    title, body = pushes[-1]
    assert title == "Logged: sold 75 SOXL @ 38.61"
    assert "+$34.50" in body and "+0.72R" in body                              # 0.46 x 75; 0.46 / 0.64
    assert pos.load(c.positions_path)["position"] == []


def test_bought_without_ticket_needs_shares(tmp_path):
    import positions as pos
    c, pushes = _desk(tmp_path)
    c.do_bought("UPS", 111.4)
    assert pushes[-1][0] == "Not logged: UPS" and pos.load(c.positions_path)["position"] == []
    c.do_bought("UPS", 111.4, 50, "pullback")
    p = pos.load(c.positions_path)["position"][0]
    assert (p["shares"], p["lane"], p["stop"]) == (50, "pullback", 0.0) and "no stop/target" in pushes[-1][1]


def test_sold_unknown_and_risk_warning(tmp_path):
    c, pushes = _desk(tmp_path, [GO])
    c.do_sold("TQQQ", 50)
    assert pushes[-1][0] == "Not logged: TQQQ"
    c.do_bought("SOXL", 38.15, 100)                                            # 0.64 x 100 = $64 > $50
    assert "over the $50 limit" in pushes[-1][1]


def test_bought_and_sold_through_handle(tmp_path):
    """The full path the phone uses (handle -> log line -> do_bought), not just do_bought."""
    import positions as pos
    c, pushes = _desk(tmp_path, [GO])
    c.handle("bought SOXL 38.15 75")
    assert pushes[-1][0] == "Logged: bought 75 SOXL @ 38.15 (scalp)"
    c.last = 0
    c.handle("bought SOXL 38.20 75")                                           # already open: no duplicate
    assert pushes[-1][0] == "Not logged: SOXL is already open"
    assert len(pos.load(c.positions_path)["position"]) == 1
    c.last = 0
    c.handle("sold SOXL 38.61")
    assert pushes[-1][0] == "Logged: sold 75 SOXL @ 38.61"


def test_practice_ticker_writes_nothing(tmp_path):
    import positions as pos
    c, pushes = _desk(tmp_path)
    c.handle("bought TEST 12.34 10")
    assert pushes[-1][0] == "Test OK: bought 10 TEST @ 12.34" and "$123.40" in pushes[-1][1]
    c.last = 0
    c.handle("sold test 12.50")
    assert pushes[-1][0] == "Test OK: sold TEST @ 12.50"
    assert not c.positions_path.exists() or pos.load(c.positions_path)["position"] == []


def test_scan_after_window_is_info_only():
    import rules
    r = rules.Result("SQQQ", "inverse", 41.0)
    r.musts.append(("Market", True, "inverse ETF, market mixed"))
    r.score = 8

    class S(FakeScanner):
        def scan(self, now, push=True):
            return [r]
    for when, ok in ((NOW, True), (NOW.replace(hour=14, minute=22), False)):
        pushes = []
        commands.Commands(S(), lambda w=when: w, lambda t, b, priority="default": pushes.append((t, b))).handle("scan")
        title, body = pushes[-1]
        if ok:
            assert title == "Scan 1:20 CT: 1 pass · mixed" and "✓ SQQQ 8/10" in body
        else:
            assert "scalp window closed" in title and "info only" in title
            assert "✓" not in body and "○ SQQQ 8/10" in body and "agents on the next scan" not in body


def test_skip_and_unskip_from_phone(tmp_path):
    import positions as pos
    assert commands.parse("skip tqqq") == ("skip", (("TQQQ",), None))
    assert commands.parse("Skip TQQQ, $soxl 3") == ("skip", (("TQQQ", "SOXL"), 3))
    assert commands.parse("unskip TQQQ") == ("unskip", (("TQQQ",),))
    for bad in ("skip", "skip 5", "skip TQQQ 0", "skip TQQQ 999", "skip TOOLONG", "unskip TQQQ 3", "skip A B C D E F"):
        assert commands.parse(bad)[0] is None, bad
    pushes, day = [], NOW.date()
    c = commands.Commands(FakeScanner(), lambda: NOW, lambda t, b, priority="default": pushes.append((t, b)))
    c.positions_path = tmp_path / "positions.toml"
    c.handle("skip TEST")
    assert pushes[-1][0] == "Test OK: skip TEST" and not c.positions_path.exists()
    c.last = 0
    c.handle("skip TQQQ UPS")                                          # scalp: today; swing: 7 days
    assert pushes[-1][0] == "Skipping TQQQ, UPS" and "TQQQ: no new-setup alerts for the rest of today." in pushes[-1][1]
    book = pos.load(c.positions_path)
    assert pos.skipped(book, day) == {"TQQQ", "UPS"}
    assert pos.skipped(book, day + dt.timedelta(days=1)) == {"UPS"}
    c.last = 0
    c.handle("unskip UPS")
    assert pos.skipped(pos.load(c.positions_path), day) == {"TQQQ"}


def test_skipped_scalp_gets_no_alert(tmp_path, monkeypatch):
    """Skips used to apply to swings only: a skipped scalp still alerted."""
    import rules
    s = scanner.Scanner(CFG, done_path=tmp_path / "done.txt")
    s.log_path = tmp_path / "scan.csv"
    now = NOW.replace(hour=10)
    monkeypatch.setattr(scanner.data, "get_bars", lambda tk, **k: {t: pd.DataFrame(
        {"close": [40.0]}, index=[pd.Timestamp(now) - pd.Timedelta(minutes=5)]) for t in tk})
    monkeypatch.setattr(scanner.data, "vix_change", lambda: (16.0, 0.0))
    monkeypatch.setattr(scanner.data, "get_quote", lambda t: (1, 1, 1))
    monkeypatch.setattr(scanner, "one_minute_vwaps", lambda t: {})
    monkeypatch.setattr(scanner.alpaca, "enabled", lambda c: False)
    monkeypatch.setattr(scanner.rules, "market_state", lambda *a: ("risk_on", {}))
    monkeypatch.setattr(scanner.rules, "chart_checks", lambda t, side, *a, **k:
                        rules.Result(ticker=t, side=side, price=40.0, score=10, ticket={"entry": 40.0}))
    monkeypatch.setattr(scanner.rules, "apply_quote_and_ticket", lambda *a, **k: None)
    monkeypatch.setattr(scanner.rules, "format_heads_up", lambda r, lane: (r.ticker, ""))
    monkeypatch.setattr(scanner.pos, "realized_today", lambda *a, **k: 0)
    monkeypatch.setattr(scanner.pos, "load", lambda *a: {"position": [], "watch": [],
                        "skip": [{"ticker": "TQQQ", "until": now.date().isoformat()}], "checked": []})
    sent = []
    monkeypatch.setattr(s, "_send_to_agents", lambda r, *a: sent.append(r.ticker) or True)
    s.scan(now, push=True)
    assert "SOXL" in sent and "TQQQ" not in sent
