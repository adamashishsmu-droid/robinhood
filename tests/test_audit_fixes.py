"""What the last review of these changes found. Each test failed before its fix."""
import datetime as dt
import json
import sys
import threading

import pandas as pd
import pytest

import agents
import commands
import dashboard
import fidelity
import positions as pos
import research_store as store
import scanner
import trial
from tests.test_audit_fills import HEAD, book, csv_day, rows          # noqa: F401  (book is a fixture)
from tests.test_autostart import CFG, CT
from tests.test_commands import GO, NOW, _desk


def test_a_release_pause_is_not_a_dead_scanner():
    cfg = {**CFG, "calendar": {**CFG["calendar"], "events": ["2026-12-22 13:00"]},
           "commands": {**CFG.get("commands", {}), "topic": ""}}       # the same with or without a local.toml
    at = lambda h, m: dt.datetime(2026, 12, 22, h, m, 20, tzinfo=CT)
    marks = dict(scan=at(12, 40).isoformat(), monitor=at(12, 59).isoformat())
    assert scanner.health_problems(marks, at(13, 0), cfg) == []
    assert scanner.health_problems(dict(marks, monitor=at(13, 15).isoformat()), at(13, 16), cfg)


def test_a_lost_day_does_not_stop_other_gaps_from_being_asked(tmp_path):
    names, day = store.tickers(CFG)[:3], dt.date(2026, 12, 22)
    asked = []

    def fetch(calls, cfg):                      # Robinhood has a price for all of them, so they stay gaps
        t = calls[0][1]["symbols"][0]
        asked.append(t)
        return [json.dumps({"data": {"results": [{"symbol": t, "interval": "5minute", "bars": [
            dict(begins_at=calls[0][1]["start_time"], open_price="1", high_price="1", low_price="1", close_price="1", volume=5)]}]}})]
    full = pd.DataFrame({k: 1.0 for k in ("open", "high", "low", "close", "volume")}, index=store.slots(day, CFG))
    bars = {t: full.drop(full.index[5]) if t in names else full for t in store.tickers(CFG)}
    for _ in range(3):
        store.explain_gaps(bars, CFG, day, day, fetch, tmp_path, most=1)
    assert sorted(asked) == sorted(names)


def test_one_bad_message_does_not_block_the_next(tmp_path):
    assert commands.parse("sold TQQQ 51 ²")[0] is None and commands.parse("skip TQQQ ²")[0] is None
    box, did = commands.Inbox(tmp_path / "inbox.json"), []

    class Desk:
        def take(self, row):
            if row["id"] == "a":
                raise RuntimeError("bad row")
            did.append(row["id"])

        def push(self, *a, **k):
            did.append("told")
    for i in "ab":
        box.add(i, 1.0, i)
    box.work(Desk())
    assert did == ["told", "b"] and box.waiting() == []


def test_a_message_that_could_not_be_saved_is_taken_when_it_comes_again(tmp_path, monkeypatch):
    box, real = commands.Inbox(tmp_path / "inbox.json"), commands.Inbox._save
    monkeypatch.setattr(commands.Inbox, "_save", lambda self: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        box.add("a", 1.0, "sold SOXL 38")
    monkeypatch.setattr(commands.Inbox, "_save", real)
    assert box.since is None and box.add("a", 1.0, "sold SOXL 38") and box.news.is_set()


def test_a_late_repeat_of_a_recorded_sale_says_it_is_recorded(tmp_path):
    c, pushes = _desk(tmp_path, [GO])
    pos.add("SOXL", "scalp", 60, 38.15, 37.5, 38.6, path=c.positions_path, plan=None)
    row = dict(id="m1", at=NOW.timestamp(), text="sold SOXL 38.61 20", sig=None, state="waiting")
    c.take(row)
    c.now_fn = lambda: NOW + dt.timedelta(hours=2)
    c.take(row)
    assert "already" in " ".join(pushes[-1]).lower() and "send it again" not in pushes[-1][1]


def test_the_repair_command_has_the_whole_price(book, monkeypatch):      # noqa: F811
    pos.add("XYZ", "catalyst", 60, 400.0, 390, 450, path=book, plan=None)
    real = pos.save
    monkeypatch.setattr(pos, "save", lambda *a, **k: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        pos.close("XYZ", 412.3456, path=book, shares=20)
    monkeypatch.setattr(pos, "save", real)
    said, = pos.problems(book)
    pos.close("XYZ", float(said.split("--close XYZ ")[1].split()[0]), path=book, shares=20)
    assert pos.problems(book) == []


def test_leaving_out_a_day_prints_the_result(tmp_path, monkeypatch, capsys):
    import scalp_backtest as sb
    idx = pd.DatetimeIndex([pd.Timestamp("2026-12-28 09:00", tz=CT)])
    bars = {"SPY": pd.DataFrame({k: [1.0] for k in ("open", "high", "low", "close", "volume")}, index=idx)}
    nothing = dict(avg_r=None, low=None, diff=None)
    monkeypatch.setattr(store, "load_bars", lambda *a: (bars, []))
    monkeypatch.setattr(store, "ARCHIVE", tmp_path)
    monkeypatch.setattr(trial, "reviews", lambda *a, **k: ([], ""))
    monkeypatch.setattr(trial, "backtest", lambda *a: ({}, nothing, nothing))
    monkeypatch.setattr(trial, "_decisions", lambda *a: {})
    monkeypatch.setattr(pos, "journal", lambda *a: [])
    monkeypatch.setattr(pos, "opened_trades", lambda *a: [])
    monkeypatch.setattr(sb, "build_records", lambda *a: None)
    monkeypatch.setattr(sb, "build_scans", lambda *a: None)
    monkeypatch.setattr(sb, "text", lambda s: "text")
    monkeypatch.setattr(sb, "scan_report", lambda *a: {"live rules": nothing})
    monkeypatch.setattr(sys, "argv", ["trial.py", "--without", "2026-12-28", "--because", "Yahoo lost the day"])
    trial.main()
    assert "PROGRESS ONLY" in capsys.readouterr().out
    saved, = (tmp_path / "runs").glob("*.json")
    assert json.loads(saved.read_text())["settings"]["left_out"] == {"2026-12-28": "Yahoo lost the day"}


def test_no_test_can_reach_the_real_review_log():
    assert agents.LOGS.resolve() != (agents.HERE / "logs").resolve()


def test_trades_the_fidelity_file_does_not_cover_are_named(book, tmp_path):      # noqa: F811
    pos.add("SOXL", "scalp", 99, 38.0, 37, 39, path=book, plan=None)
    f = tmp_path / "h.csv"
    old = dt.date.today() - dt.timedelta(days=3)
    f.write_text(HEAD + f"{csv_day(old)},YOU BOUGHT,TQQQ,X,Margin,5,50,,,,\n")
    got = fidelity.compare(fidelity.read(f), rows(book))
    assert any("SOXL" in x for x in got["not_compared"]) and "SOXL" in fidelity.text(got)
    assert fidelity.compare(fidelity.read(f), [])["not_compared"]


def test_the_phone_page_follows_a_new_address(monkeypatch):
    ips, bound, done = iter(["10.0.0.1", "10.0.0.1", "10.0.0.2"]), [], threading.Event()

    class Server:
        def __init__(self, at, handler):
            bound.append(at[0])

        def serve_forever(self):
            done.wait(5)

        def shutdown(self):
            bound.append("stopped")

        server_close = lambda self: None
    monkeypatch.setattr(dashboard, "ThreadingHTTPServer", Server)
    monkeypatch.setattr(dashboard, "addresses", lambda cfg: ["127.0.0.1", next(ips)])
    t = threading.Thread(target=lambda: pytest.raises(StopIteration, dashboard.serve_phone, {}, 1, None, sleep=lambda s: None), daemon=True)
    t.start()
    t.join(2)
    done.set()
    assert bound == ["10.0.0.1", "stopped", "10.0.0.2"]


# ---------- the second review ----------
@pytest.mark.parametrize("lost", ["sold_part", "bought_more"])
def test_repairing_a_lost_piece_keeps_the_real_result(lost, book):      # noqa: F811
    pos.add("XYZ", "scalp", 100, 100.0, 95, 110, path=book, plan=None)
    pos.more("XYZ", 101.0, 10, path=book)
    pos.close("XYZ", 98.0, path=book, shares=60)
    j = book.parent / "logs" / "trades.jsonl"
    j.write_text("".join("damaged\n" if json.loads(x)["action"] == lost else x + "\n" for x in j.read_text().splitlines()))
    assert pos.problems(book)
    pos.accept("compared with Fidelity", path=book)
    assert pos.problems(book) == [] and pos.realized_today("scalp", dt.date.today(), book) == -125.45
    pos.close("XYZ", 98.0, path=book)
    assert pos.journal(book)[0]["pnl"] == 110 * 98 - 10000 - 1010 and pos.problems(book) == []


def test_a_half_recorded_late_sale_is_finished_not_called_done(tmp_path, monkeypatch):
    c, pushes = _desk(tmp_path, [GO])
    pos.add("SOXL", "scalp", 60, 38.15, 37.5, 38.6, path=c.positions_path, plan=None)
    row = dict(id="m1", at=NOW.timestamp(), text="sold SOXL 38.61", sig=None, state="waiting")
    real = pos.save
    monkeypatch.setattr(pos, "save", lambda *a, **k: (_ for _ in ()).throw(OSError("crash")))
    c.take(row)
    monkeypatch.setattr(pos, "save", real)
    c.now_fn = lambda: NOW + dt.timedelta(hours=2)
    c.take(row)
    assert pos.problems(c.positions_path) == [] and not pos.load(c.positions_path)["position"] and len(pos.journal(c.positions_path)) == 1


def test_a_repeat_soon_after_says_already_recorded_and_opens_nothing(tmp_path):
    c, pushes = _desk(tmp_path, [GO])
    buy, sell = (dict(id=i, at=NOW.timestamp(), text=t, sig=None, state="waiting") for i, t in (("m1", "bought SOXL 38.15 60"), ("m2", "sold SOXL 38.61 40")))
    for r in (buy, buy, sell, sell):
        c.take(r)
    assert [p[0].startswith("Already recorded") for p in pushes] == [False, True, False, True]
    pos.close("SOXL", 38.6, path=c.positions_path)
    c.take(buy)
    assert pos.load(c.positions_path)["position"] == []


def test_a_double_tap_records_once(tmp_path):
    class Market:
        def get(self, *a):
            return {}, {}
    app = dashboard.App(CFG, market=Market(), positions_path=tmp_path / "positions.toml")
    pos.add("TQQQ", "scalp", 100, 50, 49, 51, path=app.ppath, plan=None)
    once = app.page().split("name=once value='")[1].split("'")[0]
    assert once not in app.page()
    for _ in range(2):
        app.action("more", dict(ticker="TQQQ", price="51", shares="50", once=once))
        app.action("close", dict(ticker="TQQQ", exit="51", sold="20", once=once))
    assert pos.load(app.ppath)["position"][0]["shares"] == 130
    app.action("close", dict(ticker="TQQQ", exit="51.1", sold="20", once=once))          # a different sale from the same page
    assert pos.load(app.ppath)["position"][0]["shares"] == 110


def test_each_part_that_fails_is_told_once(tmp_path, monkeypatch):
    s, got = scanner.Scanner(CFG, done_path=tmp_path / "done.txt"), []
    monkeypatch.setattr(scanner.alerts, "push", lambda cfg, title, *a, **k: got.append(title) or True)
    s.tell_health(["no connection for phone commands since 9:00"], NOW)
    for _ in range(2):
        s.tell_health(["no valid scan since 10:55", "no price for every position since 10:55", "no connection for phone commands since 9:00"], NOW)
    assert len(got) == 2 and "scan" in got[1]


def test_a_failed_question_counts_as_a_try(tmp_path):
    day = dt.date(2026, 12, 22)
    full = pd.DataFrame({k: 1.0 for k in ("open", "high", "low", "close", "volume")}, index=store.slots(day, CFG))
    names, asked = store.tickers(CFG)[:2], []
    bars = {t: full.drop(full.index[5]) if t in names else full for t in store.tickers(CFG)}

    def fetch(calls, cfg):
        asked.append(calls[0][1]["symbols"][0])
        raise TimeoutError
    for _ in range(2):
        with pytest.raises(TimeoutError):
            store.explain_gaps(bars, CFG, day, day, fetch, tmp_path, most=1)
    assert sorted(asked) == sorted(names)
