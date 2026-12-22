import datetime as dt
import io
import json
import threading

import commands
import scanner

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
    monkeypatch.setattr(agents, "review", lambda cfg, t, lane, note, now: seen.update(t=t, lane=lane) or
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
    assert got == ["scan"]
