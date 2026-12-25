"""Audit step 1: only the approved settings and code may produce a ticket. Each test failed on c12b20f."""
import copy
import datetime as dt
import json

import pytest

import agents
import alerts
import scanner
import signals
import trial
from tests.test_safety import CFG, GRADE, NOW, review

TICKET = dict(shares=79, entry=50.05, stop=49.5, target=50.65)


@pytest.fixture(autouse=True)
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    return tmp_path


def changed(section, **values):
    cfg = copy.deepcopy(CFG)
    cfg[section].update(values)
    return cfg


def test_changed_scalp_rules_cannot_give_a_go():
    v = review(cfg=changed("scalp", max_risk=49.0))
    assert v["verdict"] == "NO" and any("scalp rules changed" in p for p in v["problems"])
    assert review()["verdict"] == "GO"                                              # the frozen ones still can


@pytest.mark.parametrize("section,values,word", [
    ("scalp", dict(max_position=float("inf")), "max_position"),
    ("scalp", dict(daily_loss_limit=float("nan")), "daily_loss_limit"),
    ("scalp", dict(daily_loss_limit=-100.0), "daily_loss_limit"),
    ("pullback", dict(combined_risk_cap=float("nan")), "combined_risk_cap"),
    ("catalyst", dict(max_risk=900.0), "combined_risk_cap"),
    ("pullback", dict(min_score=0), "min_score"),
    ("schedule", dict(last_entry_minutes_before_close=20), "flat"),
    ("schedule", dict(no_entries_first_minutes=400), "entry"),
    ("schedule", dict(open="8.30"), "open"),
    ("tickers", dict(bull=["TQQQ", "SOXL", "TQQQ"]), "TQQQ"),
    ("agents", dict(daily_cap=-1), "daily_cap")])
def test_unusable_settings_are_named_and_block_every_lane(section, values, word):
    import settings
    cfg = changed(section, **values)
    assert any(word in p for p in settings.problems(cfg)), settings.problems(cfg)
    if section in ("scalp", "pullback", "catalyst", "tickers", "agents"):
        assert any(word in p for p in review(cfg=cfg)["problems"])


def test_local_file_cannot_quietly_change_a_rule(tmp_path):
    import settings
    (tmp_path / "config.toml").write_text((scanner.HERE / "config.toml").read_text())
    (tmp_path / "local.toml").write_text('[alerts]\nntfy_topic = "my-secret"\n[scalp]\nmax_risk = 75.0\n')
    cfg = settings.load(tmp_path)
    assert cfg["alerts"]["ntfy_topic"] == "my-secret"
    assert cfg["scalp"]["max_risk"] == 50.0                                         # config.toml stands
    said = settings.problems(cfg)
    assert any("[scalp] max_risk" in p for p in said) and "my-secret" not in " ".join(said)
    (tmp_path / "local.toml").write_text('[alerts]\nntfy_topic = "my-secret"\n[scalp]\nmax_risk = 50.0\n')
    assert settings.problems(settings.load(tmp_path)) == []                         # repeating the same value is no conflict


def test_the_placeholder_topic_is_never_sent_to(monkeypatch):
    calls = []
    monkeypatch.setattr(alerts.urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    assert alerts.push(changed("alerts", ntfy_topic="CHANGE-ME-to-something"), "GO", "x") is False
    assert alerts.push(changed("alerts", ntfy_topic=""), "GO", "x") is False
    assert calls == [] and json.loads(alerts.HISTORY.read_text().splitlines()[0])["sent"] is False


def test_review_version_covers_the_calendar_caps_scores_and_switches_but_no_secret():
    was = signals.review_version(CFG)
    for section, values in (("calendar", dict(events=["2027-03-17 13:00"])), ("pullback", dict(combined_risk_cap=500.0)),
                            ("pullback", dict(min_score=9)), ("catalyst", dict(max_risk=200.0)), ("swing", dict(exclude=[])),
                            ("alerts", dict(go_pushes=False)), ("alerts", dict(mode="ticket"))):
        assert signals.review_version(changed(section, **values)) != was, (section, values)
    for section, values in (("alerts", dict(ntfy_topic="other")), ("commands", dict(topic="other"))):
        assert signals.review_version(changed(section, **values)) == was
    cfg = copy.deepcopy(CFG)
    cfg["dashboard"] = dict(token="other")
    assert signals.review_version(cfg) == was


def test_rule_version_is_the_code_that_is_running(monkeypatch, tmp_path):
    was = signals.rule_version(CFG, "scalp")
    monkeypatch.setattr(signals, "HERE", tmp_path)                                  # files edited (or gone) after the start
    assert signals.rule_version(CFG, "scalp") == was == trial.terms()["scalp_version"]


class Bars(dict):
    pass


@pytest.mark.parametrize("mode", ["ticket", "heads_up"])
def test_no_reviewers_means_no_ticket(mode, tmp_path, monkeypatch):
    """Ticket mode with the Claude program missing used to push "buy 80 @ 49.55" on Yahoo data."""
    import pandas as pd
    cfg = changed("alerts", mode=mode, go_pushes=True)
    s = scanner.Scanner(cfg, done_path=tmp_path / "d.txt")
    s.log_path = tmp_path / "scan.csv"
    idx = pd.date_range(NOW - dt.timedelta(minutes=5), periods=1, freq="5min")
    bar = pd.DataFrame(dict(open=50.0, high=50.0, low=50.0, close=50.0, volume=1.0), index=idx)
    bars = {t: bar for t in cfg["tickers"]["bull"][:1] + cfg["market"]["index_etfs"]}
    r = scanner.rules.Result("TQQQ", "bull", 50.0, 9, ticket=dict(TICKET, reward=47.4, cost=3953.95, risk=43.45))
    r.musts, r.grades, r.stats = [("VWAP", True, "")], [], {}
    monkeypatch.setattr(scanner.data, "get_bars", lambda *a, **k: bars)
    monkeypatch.setattr(scanner.data, "vix_change", lambda *a, **k: (None, None))
    monkeypatch.setattr(scanner.data, "get_quote", lambda t: (50.0, 50.01, 50.0))
    monkeypatch.setattr(scanner, "one_minute_vwaps", lambda t: {})
    monkeypatch.setattr(scanner.rules, "market_state", lambda *a, **k: ("risk_on", {}))
    monkeypatch.setattr(scanner.rules, "chart_checks", lambda *a, **k: r)
    monkeypatch.setattr(scanner.rules, "apply_quote_and_ticket", lambda *a, **k: None)
    monkeypatch.setattr(scanner.rules, "format_heads_up", lambda r, lane: ("Check with Claude: TQQQ", "x\nRough idea: 50.05"))
    monkeypatch.setattr(scanner.pos, "load", lambda *a: {"position": [], "watch": [], "skip": [], "checked": []})
    monkeypatch.setattr(scanner.pos, "realized_today", lambda *a, **k: 0.0)
    monkeypatch.setattr(agents, "enabled", lambda cfg: False)
    sent = []
    monkeypatch.setattr(alerts, "push", lambda cfg, title, body, **k: sent.append(title + " " + body) or True)
    s.scan(NOW)
    assert len(sent) == 1
    assert "buy" not in sent[0].lower() and "50.05" not in sent[0] and "50.65" not in sent[0]


def test_a_verdict_that_cannot_be_saved_is_a_no(tmp_path, monkeypatch):
    blocked = tmp_path / "a file, not a folder"
    blocked.write_text("")
    monkeypatch.setattr(agents, "LOGS", blocked)
    v = review()
    assert v["verdict"] == "NO" and any("saved" in p for p in v["problems"])


def test_the_scanner_says_once_that_tickets_are_blocked(tmp_path, monkeypatch):
    s = scanner.Scanner(changed("scalp", max_risk=49.0), done_path=tmp_path / "d.txt")
    sent = []
    monkeypatch.setattr(alerts, "push", lambda cfg, title, body, **k: sent.append((title, body)) or True)
    s.check_setup(NOW)
    s.check_setup(NOW)
    assert len(sent) == 1 and "scalp rules changed" in sent[0][1]
