"""Audit steps 17 to 19: a measured data route, releases that a half-finished edit can't touch, and trades bought or sold in
pieces. Each test failed on 5babebb unless named a control."""
import datetime as dt
import json
import os
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

import agents
import commands
import dashboard
import data_checks
import live_grades as lg
import positions as pos
import scanner
import settings
import signals
import trial
from tests.test_autostart import CFG, CT
from tests.test_commands import GO, NOW, _desk

HERE = Path(scanner.__file__).resolve().parent
TODAY = dt.date.today().isoformat()


# ---------- step 17 ----------
def reply(symbol, n, interval="5minute"):
    t = pd.date_range("2026-12-22 14:30", periods=n, freq="5min", tz="UTC")
    bars = [dict(begins_at=x.isoformat(), open_price="1", high_price="1", low_price="1", close_price="1", volume=5) for x in t]
    return json.dumps({"data": {"results": [{"symbol": symbol, "interval": interval, "bars": bars}]}})


CALLS = [(lg.HISTORICALS, dict(symbols=["GGLL"], interval="5minute", start_time="x"))]


def test_a_reply_about_something_else_is_refused():
    fetch = data_checks.checked_fetch("GGLL", "pullback", lambda calls, cfg: [reply("GGLS", 3)], lambda: NOW)
    with pytest.raises(lg.DataProblem, match="GGLS"):
        fetch(CALLS, CFG)


def test_the_same_range_twice_is_one_range():
    """Control: two equal answers agree, and a shorter copy can't hide bars."""
    import market_data
    fetch = data_checks.checked_fetch("GGLL", "pullback", lambda calls, cfg: [reply("GGLL", 12), reply("GGLL", 12)], lambda: NOW)
    assert len(lg.parse(fetch(CALLS, CFG))[0][("GGLL", "5minute")]) == 12
    assert market_data.missing(CALLS, [reply("GGLL", 12)]) == []


def test_every_attempt_is_timed_and_says_what_was_missing(tmp_path, monkeypatch):
    import market_data
    monkeypatch.setattr(market_data, "LOG", tmp_path / "fetches.jsonl")
    monkeypatch.setattr(lg, "fetch", lambda calls, cfg: [])
    fetch = data_checks.checked_fetch("GGLL", "pullback", None, lambda: NOW)
    fetch(CALLS, CFG)                                                                  # missing first
    monkeypatch.setattr(lg, "fetch", lambda calls, cfg: [reply("GGLL", 12)])
    fetch(CALLS, CFG)
    rows = [json.loads(x) for x in (tmp_path / "fetches.jsonl").read_text().splitlines()]
    assert [r["missing"] for r in rows] == [["GGLL 5minute bars"], []] and all(r["seconds"] >= 0 and r["provider"] == "robinhood" for r in rows)
    text = market_data.report(rows)
    assert "2 fetches" in text and "1 of 2 came back incomplete" in text


def test_the_direct_route_needs_keys_only_reads_and_never_mixes(monkeypatch):
    import market_data
    with pytest.raises(ValueError, match="keys"):
        market_data.compare({**CFG, "alpaca": {}}, "SOXL", NOW)
    source = (HERE / "market_data.py").read_text() + (HERE / "alpaca.py").read_text()
    assert "/orders" not in source and "paper-api" not in source and "method=" not in source
    minutes = [dict(t=(NOW.replace(hour=8, minute=30) + dt.timedelta(minutes=i)).astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                    o=10, h=11, l=9, c=10.5, v=100, vw=10) for i in range(10)]
    got = market_data.alpaca_bars({"alpaca": dict(key_id="k", secret_key="s")}, "SOXL", NOW.replace(hour=8, minute=30), NOW,
                                  fetch=lambda p: {"bars": {"SOXL": minutes}})
    assert got["provider"] == "alpaca sip" and got["error"] is None and list(got["bars"]["volume"]) == [500, 500]
    bad = market_data.alpaca_bars({"alpaca": dict(key_id="k", secret_key="s")}, "SOXL", NOW, NOW, tries=2, sleep=lambda s: None,
                                  fetch=lambda p: (_ for _ in ()).throw(OSError("secret address")))
    assert bad["bars"] is None and bad["error"] == "OSError" and bad["tries"] == 2


def test_differences_between_two_routes_are_counted():
    import market_data
    idx = pd.date_range("2026-12-22 08:30", periods=3, freq="5min", tz=CT)
    a = pd.DataFrame(dict(close=[10.0, 10, 10], volume=[100, 100, 100]), index=idx)
    b = pd.DataFrame(dict(close=[10.0, 10.2], volume=[100, 200]), index=idx[:2])
    d = market_data.differences(a, b)
    assert d == dict(both=2, only_first=1, only_second=0, worst_price_pct=2.0, volume_ratio=1.5)


# ---------- step 18 ----------
@pytest.mark.parametrize("day", ["2026-12-24", "2026-12-25", "2026-12-28", "2026-12-27"])
def test_the_calendar_lives_in_settings_and_the_old_names_still_work(day):
    now = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(9, 20), tzinfo=CT)
    assert settings.windows(now, CFG) == scanner.windows(now, CFG) and settings.session(now.date(), CFG) == scanner.session(now.date(), CFG)
    assert settings.in_event_quiet(now, CFG) == scanner.in_event_quiet(now, CFG)
    assert (settings.windows(now, CFG) is None) == (day in ("2026-12-25", "2026-12-27"))
    if day == "2026-12-24":
        assert settings.windows(now, CFG)["close"].hour == 12


def test_the_one_ticket_you_see_stays_inside_both_limits_at_a_price_edge():
    """Control. 10.40/10.20: rules.py (frozen) rounds 50/0.20 down to 249; the ticket, sized once, says 250 and risks $50.00."""
    risk, stop = 50.0, 10.20
    assert int(risk // (10.40 - stop)) == 249
    k, problems = agents.risk_ticket(CFG, "scalp", 10.40, stop, None, {"position": []}, "SOXL")
    assert (k["shares"], k["risk"], problems) == (250, 50.0, []) and k["cost"] <= CFG["scalp"]["max_position"]
    for cents in range(5, 60):
        for entry in (9.99, 10.4, 33.33, 54.7, 101.01):
            k, _ = agents.risk_ticket(CFG, "scalp", entry, entry - cents / 100, None, {"position": []}, "SOXL")
            assert k["risk"] <= CFG["scalp"]["max_risk"] and k["cost"] <= CFG["scalp"]["max_position"]


def test_saving_through_a_link_keeps_the_link(tmp_path):
    real, rel = tmp_path / "home", tmp_path / "release"
    for d in (real / "logs", rel):
        d.mkdir(parents=True)
    (real / "positions.toml").write_text("")
    (real / "local.toml").write_text("")
    for name in ("positions.toml", "local.toml", "logs"):
        (rel / name).symlink_to(real / name)
    pos.add("TQQQ", "scalp", 10, 50, 49, 51, path=rel / "positions.toml")
    dashboard.set_local_section("alerts", {"x": "y"}, rel / "local.toml")
    assert (rel / "positions.toml").is_symlink() and (rel / "local.toml").is_symlink()
    assert pos.held_tickers(pos.load(real / "positions.toml")) == {"TQQQ"} and "x" in (real / "local.toml").read_text()


def sh(*a, cwd, **env):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, env={**os.environ, **env})


@pytest.fixture
def desk_repo(tmp_path):
    """A small checkout with private files, whose verify.py passes unless a file named broken is there."""
    repo = tmp_path / "scalp-scanner"
    repo.mkdir()
    shutil.copy(HERE / "release.sh", repo)
    shutil.copy(HERE / "research_store.py", repo)
    shutil.copy(HERE / "settings.py", repo)
    (repo / "scanner.py").write_text("print('one')\n")
    (repo / "verify.py").write_text("import pathlib, sys\nsys.exit(pathlib.Path('broken').exists())\n")
    (repo / ".gitignore").write_text("logs/\nlocal.toml\npositions.toml\nLEDGER.md\narchive/\n__pycache__/\n")
    git = lambda *a: sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a, cwd=repo)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "one")
    (repo / "logs").mkdir()
    (repo / "positions.toml").write_text("mine\n")
    return repo, git, tmp_path / "releases"


def test_a_release_ignores_edits_keeps_private_files_and_can_go_back(desk_repo):
    repo, git, rel = desk_repo
    run = lambda *a: sh("bash", "release.sh", *a, cwd=repo, RELEASES=str(rel), NO_RESTART="1")
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    now = rel / "current"
    (repo / "scanner.py").write_text("half an ed")                                      # an edit in the middle of the day
    assert (now / "scanner.py").read_text() == "print('one')\n"
    assert (now / "positions.toml").read_text() == "mine\n" and (now / "logs").resolve() == (repo / "logs").resolve()
    said = sh("python3", "-c", "import research_store as r; print(r.git_state())", cwd=now.resolve()).stdout
    assert git("rev-parse", "HEAD").stdout.strip() in said and "False" in said          # it knows what it is without git
    one = now.resolve()
    (repo / "scanner.py").write_text("print('two')\n")
    git("commit", "-qam", "two")
    assert run().returncode == 0 and now.resolve() != one and (now / "scanner.py").read_text() == "print('two')\n"
    two = now.resolve()
    (repo / "broken").write_text("")
    git("add", "-A")
    git("commit", "-qm", "three")
    bad = run()
    assert bad.returncode != 0 and now.resolve() == two and len([d for d in rel.iterdir() if not d.is_symlink()]) == 2
    assert run("--back").returncode == 0 and now.resolve() == one
    assert (repo / "positions.toml").read_text() == "mine\n"


def test_a_finished_release_has_no_file_that_can_be_edited(desk_repo):
    repo, _, rel = desk_repo
    sh("bash", "release.sh", cwd=repo, RELEASES=str(rel), NO_RESTART="1")
    assert not os.stat(rel / "current" / "scanner.py").st_mode & 0o222
    assert os.stat(repo / "positions.toml").st_mode & 0o200                             # yours stays yours


def test_the_installers_run_the_release_when_there_is_one():
    for name in ("install_autostart.sh", "install_dashboard.sh"):
        text = (HERE / name).read_text()
        assert "scalp-releases/current" in text and "cd -P" in text
    assert "release.sh" in (HERE / "update.sh").read_text()


# ---------- step 19 ----------
@pytest.fixture
def book(tmp_path):
    (tmp_path / "logs").mkdir()
    return tmp_path / "positions.toml"


def rows(book):
    return [json.loads(x) for x in (book.parent / "logs" / "trades.jsonl").read_text().splitlines()]


def test_planned_100_filled_60_sold_20_then_40(book):
    pos.add("TQQQ", "scalp", 60, 50.0, 49.0, 50.6, path=book, plan=dict(signal_id="s", review_id="r", ticket=dict(stop=49.0, entry=50.0, target=50.6, shares=100),
                                                                       verifier=dict(quote=dict(ask=49.98))))
    pos.close("TQQQ", 50.6, path=book, shares=20)
    held = pos.load(book)["position"][0]
    assert held["shares"] == 40 and pos.problems(book) == []
    assert pos.realized_today("scalp", dt.date.today(), book) == 12.0 and pos.journal(book) == []
    pos.close("TQQQ", 49.0, path=book)
    done, = pos.journal(book)
    assert (done["shares"], done["pnl"], done["r"]) == (60, -28.0, -0.47)                # 20 x 0.60 - 40 x 1.00, over a $60 risk
    assert round(done["exit"], 4) == round((20 * 50.6 + 40 * 49) / 60, 4)
    assert pos.realized_today("scalp", dt.date.today(), book) == -28.0 and pos.realized_low("scalp", dt.date.today(), book) == -28.0
    assert len({r["id"] for r in rows(book)}) == 1 and len({r["fill"] for r in rows(book)}) == 3       # one trade, three fills
    t = dict(trial.terms(), fills_from="2026-01-01")
    f = trial.fills(pos.journal(book), t, pos.opened_trades(book))
    assert (f["n"], f["slips"], f["median_slip"]) == (1, 1, 2.0) and pos.results(pos.journal(book))["all"]["n"] == 1


def test_a_loss_taken_in_pieces_counts_at_once(book):
    pos.add("SOXL", "scalp", 100, 50.0, 49.0, 51, path=book, plan=None)
    pos.close("SOXL", 48.0, path=book, shares=60)
    assert pos.realized_low("scalp", dt.date.today(), book) == -120.0


def test_more_shares_average_the_price_and_keep_the_first_stop(book):
    pos.add("UPS", "catalyst", 60, 100.0, 95.0, 120, path=book, plan=None)
    pos.move_stop("UPS", 100, path=book)
    pos.more("UPS", 102.0, 40, path=book)
    p = pos.load(book)["position"][0]
    assert (p["shares"], round(p["entry"], 4), p["orig_stop"]) == (100, 100.8, 95.0) and pos.problems(book) == []
    pos.close("UPS", 110.8, path=book)
    done, = pos.journal(book)
    assert done["pnl"] == 1000.0 and done["r"] == 1.72                                  # 10.00 a share over 5.80


def test_more_after_a_partial_sale_still_adds_up_to_the_cash(book):
    pos.add("UPS", "catalyst", 100, 50.0, 48.0, 60, path=book, plan=None)
    pos.close("UPS", 51.0, path=book, shares=40)
    pos.more("UPS", 52.0, 40, path=book)
    pos.close("UPS", 53.0, path=book)
    assert pos.journal(book)[0]["pnl"] == 40 * 51 + 100 * 53 - 100 * 50 - 40 * 52


def test_selling_more_than_you_hold_is_questioned(book):
    pos.add("TQQQ", "scalp", 60, 50, 49, 51, path=book, plan=None)
    for n in (61, 0, -5):
        with pytest.raises(ValueError):
            pos.close("TQQQ", 50, path=book, shares=n)
    assert pos.load(book)["position"][0]["shares"] == 60


def test_a_crash_between_the_journal_and_the_book_shows_and_is_finished_once(book, monkeypatch):
    pos.add("TQQQ", "scalp", 60, 50, 49, 51, path=book, plan=None)
    real = pos.save
    monkeypatch.setattr(pos, "save", lambda *a, **k: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        pos.close("TQQQ", 50.5, path=book, shares=20)
    monkeypatch.setattr(pos, "save", real)
    assert any("TQQQ" in x and "again" in x for x in pos.problems(book))
    pos.close("TQQQ", 50.5, path=book, shares=20)
    assert pos.problems(book) == [] and pos.load(book)["position"][0]["shares"] == 40
    assert [r["action"] for r in rows(book)] == ["opened", "sold_part"]


def test_a_share_count_changed_by_hand_is_a_problem_until_you_say_why(book):
    pos.add("TQQQ", "scalp", 60, 50, 49, 51, path=book, plan=None)
    book.write_text(book.read_text().replace("shares = 60", "shares = 55"))
    assert any("55" in x and "60" in x for x in pos.problems(book))
    pos.accept("Fidelity shows 55", path=book)
    assert pos.problems(book) == []
    pos.close("TQQQ", 51, path=book)
    assert pos.problems(book) == [] and pos.journal(book)[0]["pnl"] == 55.0


def test_a_trade_from_before_ids_can_be_sold_in_pieces(book):
    p = dict(ticker="MUU", lane="hold", shares=60, entry=16.52, stop=12.56, target=21.48, opened="2026-12-01")
    pos.save(dict(position=[p], watch=[], skip=[], checked=[]), book)
    (book.parent / "logs" / "trades.jsonl").write_text(json.dumps(dict(p, action="opened", date="2026-12-01")) + "\n")
    pos.close("MUU", 17.52, path=book, shares=20)
    pos.close("MUU", 18.52, path=book)
    assert pos.journal(book)[0]["pnl"] == 100.0 and pos.opened_trades(book)[0]["shares"] == 60
    assert pos.load(book)["position"] == [] and pos.problems(book) == [] and pos._unsold(rows(book)) == []


def test_the_phone_never_guesses_shares_or_a_lane(tmp_path):
    c, pushes = _desk(tmp_path, [GO])
    c.handle("bought SOXL 38.15")
    assert pushes[-1][0] == "Not logged: SOXL" and "shares" in pushes[-1][1] and not pos.load(c.positions_path)["position"]
    c.handle("bought UPS 111.4 50")
    assert pushes[-1][0] == "Not logged: UPS" and "lane" in pushes[-1][1] and not pos.load(c.positions_path)["position"]
    c.handle("bought UPS 111.4 50 catalyst")
    assert pos.load(c.positions_path)["position"][0]["lane"] == "catalyst"


def test_the_phone_sells_and_buys_in_pieces_and_a_repeat_does_nothing(tmp_path):
    c, pushes = _desk(tmp_path, [GO])
    row = lambda text, i: dict(id=f"m{i}", at=NOW.timestamp(), text=text, sig=None, state="waiting")
    c.take(row("bought SOXL 38.15 60", 1))
    c.take(row("more SOXL 38.17 15", 2))
    c.take(row("more SOXL 38.17 15", 2))                                                # the Mac crashed before noting it was done
    c.take(row("sold SOXL 38.61 25", 3))
    c.take(row("sold SOXL 38.61 25", 3))
    held, = pos.load(c.positions_path)["position"]
    assert held["shares"] == 50 and "50 left" in pushes[-2][1] and pushes[-1][0].startswith("Already recorded")
    c.take(row("sold SOXL 38.61", 4))
    assert pos.load(c.positions_path)["position"] == [] and len(pos.journal(c.positions_path)) == 1


def test_the_dashboard_sells_in_pieces(tmp_path):
    app = dashboard.App(CFG, market=object(), positions_path=tmp_path / "positions.toml")
    pos.add("TQQQ", "scalp", 60, 50, 49, 51, path=app.ppath, plan=None)
    assert "40 left" in app.action("close", dict(ticker="TQQQ", exit="50.5", sold="20"))
    assert "60" in app.action("more", dict(ticker="TQQQ", price="50.2", shares="20"))
    app.action("close", dict(ticker="TQQQ", exit="50.5", sold=""))
    assert len(pos.journal(app.ppath)) == 1


HEAD = "Run Date,Action,Symbol,Description,Type,Quantity,Price ($),Commission ($),Fees ($),Amount ($),Settlement Date\n"


def csv_day(day=None):
    return (day or dt.date.today()).strftime("%m/%d/%Y")


def test_a_fidelity_file_is_compared_and_never_written(book, tmp_path):
    import fidelity
    pos.add("TQQQ", "scalp", 60, 50.0, 49, 51, path=book, plan=None)
    pos.close("TQQQ", 50.6, path=book, shares=20)
    pos.close("TQQQ", 50.2, path=book)
    f = tmp_path / "h.csv"
    d = csv_day()
    f.write_text("\n\n" + HEAD + f"{d},YOU BOUGHT TQQQ (Margin),TQQQ,X,Margin,35,50.00,,,-1750,\n{d},YOU BOUGHT TQQQ,TQQQ,X,Margin,25,50.00,,,-1250,\n"
                 f"{d},YOU SOLD TQQQ,TQQQ,X,Margin,-20,50.60,,,1012,\n{d},YOU SOLD TQQQ,TQQQ,X,Margin,-40,50.20,,,2008,\n"
                 f"{d},DIVIDEND RECEIVED,SPY,X,Cash,,,,,5,\n" + '"The data and information in this file is provided"\n')
    before = book.read_bytes(), (book.parent / "logs" / "trades.jsonl").read_bytes()
    first = fidelity.compare(fidelity.read(f), rows(book))
    assert first == fidelity.compare(fidelity.read(f), rows(book)) == dict(same=2, differ=[], only_fidelity=[], only_desk=[], unclear=[], not_compared=[])
    assert before == (book.read_bytes(), (book.parent / "logs" / "trades.jsonl").read_bytes())


def test_fidelity_rows_that_do_not_fit_are_shown(book, tmp_path):
    import fidelity
    pos.add("TQQQ", "scalp", 60, 50.0, 49, 51, path=book, plan=None)
    pos.close("TQQQ", 50.6, path=book)
    pos.add("TQQQ", "scalp", 30, 51.0, 50, 52, path=book, plan=None)
    f, d = tmp_path / "h.csv", csv_day()
    f.write_text(HEAD + f"{d},YOU BOUGHT,TQQQ,X,Margin,80,50.30,,,,\n{d},YOU SOLD,TQQQ,X,Margin,-60,50.40,,,,\n{d},YOU BOUGHT,AMD,X,Cash,5,200,,,,\n")
    got = fidelity.compare(fidelity.read(f), rows(book))
    assert len(got["unclear"]) == 1 and "TQQQ" in got["unclear"][0]                     # two desk buys, and the total fits neither
    assert len(got["differ"]) == 1 and len(got["only_fidelity"]) == 1 and "AMD" in got["only_fidelity"][0]
    f.write_text("Symbol,Quantity\nTQQQ,5\n")
    with pytest.raises(ValueError, match="history"):
        fidelity.read(f)


def test_the_export_has_one_line_per_trade_and_can_be_made_again(book):
    pos.add("TQQQ", "scalp", 60, 50, 49, 51, path=book, plan=None)
    pos.close("TQQQ", 50.6, path=book, shares=20)
    pos.close("TQQQ", 50.6, path=book)
    f = pos.export(book)
    first = f.read_text()
    assert pos.export(book).read_text() == first and len(first.splitlines()) == 2


def test_the_recap_names_each_piece(book):
    import monitor
    pos.add("TQQQ", "scalp", 60, 50, 49, 51, path=book, plan=None)
    pos.more("TQQQ", 50.2, 10, path=book)
    pos.close("TQQQ", 50.6, path=book, shares=20)
    pos.close("TQQQ", 50.5, path=book)
    body = monitor.day_recap(pos.load(book), {}, {}, [], pos.trades_on(dt.date.today(), book), set(), set(), NOW, "x")[1]
    assert "Bought 10 more TQQQ @ 50.20" in body and "Sold 20 TQQQ (scalp) @ 50.60" in body and "Sold 50 TQQQ (scalp) @ 50.50" in body
