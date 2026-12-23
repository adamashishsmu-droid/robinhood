"""No test may reach Claude or Yahoo: a missing stub should fail at once, not spend the plan."""
import pytest

import agents
import data


@pytest.fixture(autouse=True)
def no_outside_calls(monkeypatch):
    def blocked(*a, **k):
        raise AssertionError("a test tried to call Claude or download data: stub it")
    monkeypatch.setattr(agents, "claude_path", lambda: "claude-is-blocked-in-tests")
    monkeypatch.setattr(data.yf, "Ticker", blocked)
    monkeypatch.setattr(data.yf, "download", blocked)
