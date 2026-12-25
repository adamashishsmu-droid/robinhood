"""Audit steps 5 and 6: a trade is never lost or counted twice, and a limit that was hit stays hit.
Everything here uses temporary folders. Each test failed on c12b20f unless it is named a control."""
import datetime as dt
import json

import pytest

import agents
import positions as pos
import scanner
import trial
from tests.test_safety import CFG, LIVE_STOP, NOW, review

RECORDS = agents.record_problems if hasattr(agents, "record_problems") else None      # conftest replaces it during tests
TODAY = dt.date.today()


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path / "verdicts")
    return tmp_path / "positions.toml"


def journal_file(desk):
    return desk.parent / "logs" / "trades.jsonl"


def buy(desk, t="TQQQ", lane="scalp", n=100, at=50, stop=49.5):
    return pos.add(t, lane, n, at, stop, 51, path=desk)


def failing(monkeypatch, name, times=1):
    """Make one step fail, as a crash or a full disk would."""
    real, left = getattr(pos, name), [times]

    def f(*a, **k):
        if left[0]:
            left[0] -= 1
            raise OSError("disk full")
        return real(*a, **k)
    monkeypatch.setattr(pos, name, f)


# ---------- records ----------
def test_three_identical_trades_are_three_trades(desk, monkeypatch):
    buy(desk), pos.close("TQQQ", 49, path=desk)
    buy(desk), pos.close("TQQQ", 50.5, path=desk)
    failing(monkeypatch, "_append")                                                   # the third buy never reaches the journal
    buy(desk)
    assert pos.load(desk)["position"] and pos.problems(desk)                          # still tracked, and new tickets stop
    pos.close("TQQQ", 49, path=desk)
    assert [t["pnl"] for t in pos.journal(desk)] == [-100.0, 50.0, -100.0]
    assert pos.problems(desk) == [] and len(pos.opened_trades(desk)) == 3
    assert len({t["id"] for t in pos.journal(desk)}) == 3


def test_a_crash_after_the_journal_does_not_repeat_the_buy(desk, monkeypatch):
    failing(monkeypatch, "save")
    with pytest.raises(OSError):
        buy(desk)
    assert any("TQQQ" in p for p in pos.problems(desk))                               # bought, but not in the book
    buy(desk)
    assert len(pos.opened_trades(desk)) == 1 and pos.problems(desk) == []


def test_a_crash_during_a_sale_counts_once(desk, monkeypatch):
    buy(desk)
    failing(monkeypatch, "save")
    with pytest.raises(OSError):
        pos.close("TQQQ", 49, path=desk)
    assert pos.problems(desk)
    pos.close("TQQQ", 49, path=desk)
    assert [t["pnl"] for t in pos.journal(desk)] == [-100.0] and pos.problems(desk) == []


@pytest.mark.parametrize("harm", ["bad line", "cut short", "gone", "locked"])
def test_a_damaged_journal_stops_new_tickets_but_not_records(desk, harm, monkeypatch):
    buy(desk), pos.close("TQQQ", 49, path=desk)
    f = journal_file(desk)
    if harm == "bad line":
        f.write_text(f.read_text()[:-30] + "\n")
    elif harm == "cut short":
        f.write_text(f.read_text().splitlines()[0] + "\n")
    elif harm == "gone":
        f.unlink()
    else:
        f.chmod(0)
    try:
        assert pos.problems(desk)
        monkeypatch.setattr(agents, "record_problems", lambda: RECORDS(desk))
        v = review()
        assert v["verdict"] == "NO" and any("trade records" in p for p in v["problems"])
        if harm != "locked":
            assert LIVE_STOP(desk, desk.parent / "d.json") or harm != "bad line"
    finally:
        f.exists() and f.chmod(0o600)
    buy(desk, "SOXL")                                                                  # what really happened can still be recorded
    pos.close("SOXL", 50.2, path=desk)
    assert pos.load(desk)["position"] == [] and pos.journal(desk)[-1]["ticker"] == "SOXL"


def test_control_a_new_desk_has_no_problems(desk):
    assert pos.problems(desk) == []


def test_an_unreadable_book_stops_new_tickets(desk):
    desk.write_text("[[position]\nbroken")
    assert pos.problems(desk)


def test_accepting_the_records_repairs_them_and_says_why(desk, monkeypatch):
    failing(monkeypatch, "_append")
    buy(desk)
    with pytest.raises(ValueError):
        pos.accept("", path=desk)
    pos.accept("checked against Fidelity", path=desk)
    assert pos.problems(desk) == [] and len(pos.opened_trades(desk)) == 1
    assert "checked against Fidelity" in journal_file(desk).read_text()


def test_a_sale_needs_a_price_and_a_correction_needs_a_reason(desk):
    import dashboard
    buy(desk)
    app = dashboard.App(CFG, positions_path=desk, today_fn=lambda: TODAY)
    for x in (None, "", "  "):
        with pytest.raises(ValueError):
            pos.close("TQQQ", x, path=desk)
        with pytest.raises(ValueError):
            app.action("close", {"ticker": "TQQQ", "exit": x})
    with pytest.raises(ValueError):
        pos.remove("TQQQ", " ", path=desk)
    assert pos.held_tickers(pos.load(desk)) == {"TQQQ"}
    app.action("remove", {"ticker": "TQQQ", "reason": "typed the wrong ticker"})
    assert pos.load(desk)["position"] == [] and pos.opened_trades(desk) == [] and pos.problems(desk) == []
    assert "typed the wrong ticker" in journal_file(desk).read_text()


def test_positions_from_before_ids_still_close(desk):
    desk.write_text('[[position]]\nticker = "MUU"\nlane = "earnings"\nshares = 60\nentry = 16.52\nstop = 12.56\ntarget = 21.48\nopened = "2026-12-17"\n')
    assert pos.problems(desk) == []
    pos.close("MUU", 18.4, path=desk)
    assert pos.journal(desk)[0]["pnl"] == 112.8 and pos.problems(desk) == []


# ---------- limits ----------
def test_the_daily_limit_stays_hit_after_a_winner(desk, monkeypatch):
    buy(desk), pos.close("TQQQ", 49, path=desk)
    buy(desk), pos.close("TQQQ", 50.5, path=desk)
    assert pos.realized_today("scalp", TODAY, desk) == -50.0                           # the net is still shown as it is
    low = pos.realized_low("scalp", TODAY, desk)
    assert low == -100.0 and pos.realized_low("scalp", TODAY + dt.timedelta(days=1), desk) == 0.0
    monkeypatch.setattr(agents, "lost_today", lambda day: low)
    assert review()["verdict"] == "NO"


def write(desk, slips=(), pnls=()):
    f = journal_file(desk)
    f.parent.mkdir(exist_ok=True)
    base = dict(lane="scalp", opened="2026-12-28", date="2026-12-28")
    rows = [dict(base, action="opened", entry=round(50 + s / 100, 6), plan_ask=50.0) for s in slips]
    rows += [dict(base, action="closed", exit=1, pnl=p) for p in pnls]
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.mark.parametrize("slips,stopped", [
    ([3] * 20 + [0, 0] * 10, True), ([2.04] * 20, True), ([2] * 20, False), ([2] * 40, False), ([3] * 19, False)])
def test_the_slippage_stop_is_judged_as_each_fill_comes_in(desk, slips, stopped):
    write(desk, slips)
    assert bool(LIVE_STOP(desk, desk.parent / "d.json")) is stopped


def test_the_shown_median_and_the_assumed_cost_are_unchanged(desk):
    write(desk, [2.04] * 20)
    f = trial.fills(pos.journal(desk), trial.terms(), pos.opened_trades(desk))
    assert f["median_slip"] == 2.0 and trial.cost(f, trial.terms()) == 2


def decided(desk, **kept):
    p = desk.parent / "d.json"
    p.write_text(json.dumps({trial.terms()["scalp_version"]: kept}))
    return p


day = dt.date.fromisoformat


def test_a_saved_review_that_failed_stops_scalps_by_itself(desk):
    said = lambda text: dict(decision=text)
    assert LIVE_STOP(desk, decided(desk, interim=said("STOP: 0R or less after costs")), today=day("2027-03-22"))
    ok = said("Continue. Final review: 2027-06-16.")
    assert LIVE_STOP(desk, decided(desk, interim=ok), today=day("2027-03-23")) == ""
    assert LIVE_STOP(desk, decided(desk, interim=ok, final=said("FAIL: the edge wasn't shown.")), today=day("2027-06-16"))
    assert LIVE_STOP(desk, decided(desk, interim=ok, final=said("PASS")), today=day("2027-07-01")) == ""
    for broken in ("[]", "{", '{"%s": []}' % trial.terms()["scalp_version"]):
        p = desk.parent / "d.json"
        p.write_text(broken)
        assert LIVE_STOP(desk, p, today=day("2026-12-28")), broken


def test_an_overdue_review_stops_scalps_until_it_is_decided(desk):
    none = desk.parent / "none.json"
    assert LIVE_STOP(desk, none, today=day("2027-01-08")) == ""                         # Jan 7 only looks at fills
    assert LIVE_STOP(desk, none, today=day("2027-03-22")) == ""
    assert "interim review" in LIVE_STOP(desk, none, today=day("2027-03-23"))
    assert not none.exists()                                                           # nothing permanent is written for it


def test_the_scanner_reminds_you_a_review_is_due(tmp_path, monkeypatch):
    s = scanner.Scanner(CFG, done_path=tmp_path / "d.txt")
    sent = []
    monkeypatch.setattr(scanner.alerts, "push", lambda cfg, title, body, **k: sent.append(title) or True)
    monkeypatch.setattr(trial, "DECISIONS", tmp_path / "none.json")
    for d in (dt.datetime(2027, 3, 19, 9, 0, tzinfo=scanner.CT), dt.datetime(2027, 3, 22, 9, 0, tzinfo=scanner.CT)):
        s.check_setup(d), s.check_setup(d)
    assert [t for t in sent if "review" in t] == ["Trial: the interim review is due"]
