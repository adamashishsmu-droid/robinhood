"""Found by the code review of the audit fixes. Each test failed before its fix."""
import copy
import datetime as dt
import json

import pytest

import agents
import alerts
import positions as pos
import scanner
import settings
import signals
import trial
from tests.test_audit_records import TODAY, buy, journal_file
from tests.test_audit_sending import CFG, EVENT, NEWS, NOW, Phone, desk, later, publish, review, scalp, swing      # noqa: F401
from tests.test_safety import lane2

SETUP = agents.setup_problems


def path(desk):
    return desk / "positions.toml"


def test_an_old_position_can_be_sold_after_the_records_were_accepted(desk):
    path(desk).write_text('[[position]]\nticker = "MUU"\nlane = "earnings"\nshares = 60\nentry = 16.52\nstop = 12.56\ntarget = 21.48\nopened = "2026-12-17"\n')
    pos.accept("compared with Fidelity", path=path(desk))
    pos.close("MUU", 18.4, path=path(desk))
    assert pos.journal(path(desk))[0]["pnl"] == 112.8


@pytest.mark.parametrize("harm", ["trial.toml", "news", "scalp"])
def test_broken_settings_never_stop_the_alerts_on_what_you_hold(harm, desk, monkeypatch):
    from tests.test_autostart import FakeClock, stubbed
    clock = FakeClock(NOW.replace(hour=9, minute=0))
    s, calls = stubbed(clock, desk)
    monkeypatch.setattr(agents, "enabled", lambda cfg: False)
    monkeypatch.setattr(alerts, "push", lambda *a, **k: True)
    if harm == "trial.toml":
        monkeypatch.setattr(trial, "terms", lambda *a: (_ for _ in ()).throw(ValueError("broken")))
    else:
        s.cfg = {k: v for k, v in s.cfg.items() if k != harm}
    assert SETUP(s.cfg, "scalp")                                                   # a reason, not a crash
    s.check_setup(NOW)


def test_a_real_no_is_not_bad_luck_because_the_quote_got_old(monkeypatch):
    clock = iter([0, 0, 0] + [150] * 30)
    monkeypatch.setattr(agents, "time", type("T", (), {"monotonic": staticmethod(lambda: next(clock))}))
    v = scalp(final={"verdict": "NO", "rule_broken": "halt"})
    assert v["verdict"] == "NO" and v["unlucky"] is False


def test_a_danger_that_was_found_is_shown_even_when_coverage_was_short(monkeypatch):
    news = dict(NEWS, news_source="web search only", searches=["TQQQ news"], blocks=[{"type": "offering", "detail": "10M shares"}])
    v = review(news=news)
    assert any("10M shares" in p for p in v["problems"]) and v["unlucky"] is False


def test_a_half_size_swing_is_checked_at_half_size(desk):
    pos.add("UPS", "catalyst", 100, 100, 96, 110, path=path(desk))                  # $400 open
    v = review(lane="catalyst", ticker="AAPL", news=EVENT, verifier=lane2(risk_scale=0.5), book=None)
    assert v["ticket"]["risk"] == 150 and publish(v, Phone())


def test_the_dashboard_shows_a_ticket_only_if_it_was_sent(desk, monkeypatch):
    import dashboard
    monkeypatch.setattr(dashboard, "LOGS", agents.LOGS)
    show = lambda: dashboard.agent_reviews_html(CFG, NOW.date(), NOW)
    v = scalp()
    publish(v, Phone(), later(seconds=150))
    assert ">WAIT<" in show() and "50.05" not in show()
    publish(v, Phone())
    assert ">GO<" in show() and "Ticket:" in show()


def test_a_ticket_that_may_have_arrived_is_called_back():
    v, got = swing(), []

    def phone(title, body, ready=None, result=None, **k):
        if ready:
            result.update(unsure=True, stopped="the quote is 125 seconds old")
            return False
        got.append(title + body)
    publish(v, phone)
    assert len(got) == 1 and "may have arrived" in got[0] and "no ticket" not in got[0]


@pytest.mark.parametrize("flag,lane,want", [
    ("Fed may halt rate cuts", "scalp", "GO"), ("Nvidia suspended China shipments", "scalp", "GO"),
    ("CoreWeave announces share offering", "scalp", "GO"), ("TQQQ share offering", "scalp", "NO"), ("QQQ halted", "scalp", "NO"),
    ("Trading suspended pending news", "scalp", "NO"), ("Announced a secondary offering", "catalyst", "NO")])
def test_only_remarks_about_this_stock_count_as_a_halt_or_offering(flag, lane, want):
    v = swing(news=dict(red_flags=[flag])) if lane == "catalyst" else review(news=dict(NEWS, red_flags=[flag]))
    assert v["verdict"] == want, v["problems"]


@pytest.mark.parametrize("text", ["2027-2-28", "soon", "", 20270228])
def test_a_mistyped_calendar_date_covers_nothing(text):
    cfg = copy.deepcopy(CFG)
    cfg["calendar"]["covered_through"] = text
    assert not agents.calendar_covered(cfg, dt.date(2026, 12, 22))
    assert any("covered_through" in p for p in settings.problems(cfg))


def test_an_undecidable_review_says_why(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(trial, "live_stop", lambda: "the interim review was due and isn't decided: run python3 trial.py")
    monkeypatch.setattr(trial, "reviews", lambda *a, **k: ([], "can't be decided: bars are missing for 2027-02-01"))
    monkeypatch.setattr(trial, "DECISIONS", tmp_path / "none.json")
    monkeypatch.setattr(trial.pos, "journal", lambda *a: [])
    monkeypatch.setattr(trial.pos, "opened_trades", lambda *a: [])
    import research_store
    monkeypatch.setattr(research_store, "load_bars", lambda *a: ({}, []))
    monkeypatch.setattr("sys.argv", ["trial.py"])
    with pytest.raises(SystemExit) as e:
        trial.main()
    assert e.value.code == 1 and "bars are missing" in capsys.readouterr().err


def test_accepting_the_records_cannot_erase_a_loss(desk):
    p = path(desk)
    buy(p), pos.close("TQQQ", 49, path=p)
    f = journal_file(p)
    whole = f.read_text()
    for harmed in (whole[:-30] + "\n", whole.splitlines()[0] + "\n"):              # the sale is damaged, then gone
        f.write_text(harmed)
        with pytest.raises(ValueError):
            pos.accept("compared with Fidelity", path=p)
        assert f.read_text() == harmed and pos.problems(p)
    buy(p), pos.close("TQQQ", 49, path=p)                                          # the way back: record it again
    pos.accept("recorded the sale again", path=p)
    assert pos.realized_low("scalp", TODAY, p) == -100.0 and pos.problems(p) == []


def test_a_restored_trade_keeps_its_date_and_its_go(desk):
    p = path(desk)
    pos.add("TQQQ", "scalp", 100, 50, 49.5, 51, path=p, plan=dict(review_id="r1", signal_id="s1", ticket=dict(entry=50.05, stop=49.5, target=50.65), verifier={}))
    first = pos.load(p)["position"][0]
    f = journal_file(p)
    f.write_text(f.read_text().replace(TODAY.isoformat(), "2026-12-01"))
    pos.save(dict(pos.load(p), position=[]), p)                                    # the book lost it
    buy(p)
    again = pos.load(p)["position"][0]
    assert again == dict(first, opened="2026-12-01") and again["plan_stop"] == 49.5


def test_the_close_task_asks_for_the_price():
    text = (scanner.HERE / ".vscode" / "tasks.json").read_text()
    task = text[text.index('"Close a position'):].splitlines()[0]
    assert "--close ${input:ticker} ${input:exitPrice}" in task and '"id": "exitPrice"' in text


# ---------- the second review ----------
@pytest.mark.parametrize("flag", ["Announced a $50M public offering; trading resumed at 10:15",
                                  "No stock offering last month, but a public offering of TQQQ was announced today"])
def test_a_second_half_of_a_remark_does_not_hide_an_offering(flag):
    assert review(news=dict(NEWS, red_flags=[flag]))["verdict"] == "NO"


@pytest.mark.parametrize("entry,ids", [(123.4567, True), (50, False)])
def test_the_printed_way_back_works_for_any_price_and_for_old_trades(entry, ids, desk):
    p, f = path(desk), journal_file(path(desk))
    pos.add("TQQQ", "scalp", 100, entry, entry - 0.5123, entry + 1, path=p)
    if not ids:                                                                     # a trade from before ids existed
        old = {k: v for k, v in pos.load(p)["position"][0].items() if k != "id"}
        pos.save(dict(pos.load(p), position=[old]), p)
        f.write_text("".join(json.dumps({k: v for k, v in json.loads(x).items() if k != "id"}) + "\n" for x in f.read_text().splitlines()))
    pos.close("TQQQ", entry - 1.2, path=p)
    f.write_text(f.read_text()[:-30] + "\n")
    with pytest.raises(ValueError) as e:
        pos.accept("compared with Fidelity", path=p)
    pos.add(*str(e.value).split("--add ")[1].split("   ")[0].split(), path=p)
    pos.close("TQQQ", entry - 1.2, path=p)
    pos.accept("recorded the sale again", path=p)
    assert pos.realized_low("scalp", TODAY, p) == -120.0 and pos.problems(p) == [] and len(pos.opened_trades(p)) == 1
