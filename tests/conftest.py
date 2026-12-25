"""No test may reach Claude or Yahoo: a missing stub should fail at once, not spend the plan."""
from pathlib import Path

import pytest

import agents
import alerts
import data
import market_data
import positions
import trial


@pytest.fixture(autouse=True)
def no_outside_calls(monkeypatch, tmp_path_factory):
    def blocked(*a, **k):
        raise AssertionError("a test tried to call Claude or download data: stub it")
    monkeypatch.setattr(agents, "claude_path", lambda: "claude-is-blocked-in-tests")
    monkeypatch.setattr(data.yf, "Ticker", blocked)
    monkeypatch.setattr(data.yf, "download", blocked)
    # your real losses and trial decisions must not change what a test sees
    monkeypatch.setattr(agents, "lost_today", lambda day: 0.0)
    monkeypatch.setattr(agents, "record_problems", lambda path=None: [])
    monkeypatch.setattr(trial, "live_stop", lambda: "")
    # and no test may write to them
    real_lock = positions._lock

    def lock(path):
        if Path(path).resolve().parent == Path(positions.__file__).resolve().parent:
            raise AssertionError("a test tried to change the real positions: pass path=")
        return real_lock(path)
    monkeypatch.setattr(positions, "_lock", lock)
    # and no push, ping or line in the real alert history
    monkeypatch.setattr(alerts.urllib.request, "urlopen", blocked)
    monkeypatch.setattr(alerts, "heartbeat", lambda cfg, *a: False)
    monkeypatch.setattr(market_data, "LOG", tmp_path_factory.mktemp("fetches") / "fetches.jsonl")
    monkeypatch.setattr(agents, "LOGS", tmp_path_factory.mktemp("logs"))
    monkeypatch.setattr(alerts, "HISTORY", tmp_path_factory.mktemp("history") / "alerts.jsonl")
