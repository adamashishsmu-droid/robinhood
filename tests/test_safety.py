"""Bugs found by the Dec 23, 2026 outside review. Each test failed on the code before the fix."""
import copy
import datetime as dt
import json
import threading
import time

import pandas as pd
import pytest

import agents
import alerts
import commands
import data
import data_checks
import desk_store
import live_grades as lg
import positions as pos
import scanner
import signals
import trial
import verify

CFG = scanner.load_cfg()
CFG["alerts"]["go_pushes"] = True
CT = scanner.CT
LIVE_STOP = trial.live_stop                     # conftest replaces it during tests
NOW = dt.datetime(2026, 12, 22, 10, 5, tzinfo=CT)
EMPTY = {"position": [], "watch": [], "skip": [], "checked": []}
NEWS = {"catalyst": "Investor day Dec 28", "red_flags": [], "blocks": [], "news_source": "news feed",
        "checked": dict(halt="clear", offering="clear", release="clear", earnings="clear"),
        "sentiment": "neutral", "earnings_date": "2027-02-10", "catalyst_date": "2026-12-28", "catalyst_source": "Company site"}
GRADE = dict(price=50.0, score=10, musts_pass=True, checks=[], entry=50.05, stop=49.5, target=50.65, summary="", grader="python")


@pytest.fixture(autouse=True)
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    return tmp_path


def review(final=None, news=NEWS, lane="scalp", ticker="TQQQ", now=NOW, grade=GRADE, cfg=CFG, book=EMPTY, verifier=None):
    def run(prompt, *a, **k):
        if "News and catalyst" in prompt:
            if isinstance(news, Exception):
                raise news
            return copy.deepcopy(news)
        return final if final is not None else {"verdict": "GO"}
    def grader(cfg, t, lane, at):
        v = dict(verifier if lane == "catalyst" else grade)
        q = v.get("quote", dict(bid=50.0, ask=50.01))
        return v if "data_problem" in v else dict(v, quote=dict(dict(time=at.isoformat()), **q))
    return agents.review(cfg, ticker, lane, "", now, runner=run, book=book, grader=grader)


# ---------- verdicts fail closed ----------
def test_a_clean_setup_is_still_a_go():
    assert review()["verdict"] == "GO"


@pytest.mark.parametrize("final", [{}, [], {"verdict": None}, {"verdict": "MAYBE"}])
def test_no_answer_never_becomes_a_go(final):
    assert review(final)["verdict"] == "NO"


@pytest.mark.parametrize("news", [
    RuntimeError("timeout"), {}, [], dict(NEWS, news_source="none"),
    {k: v for k, v in NEWS.items() if k != "blocks"}, dict(NEWS, blocks="halt"),
    dict(NEWS, blocks=[{"type": "halt", "detail": "LULD"}]), dict(NEWS, blocks=[{"type": "offering"}])])
def test_failed_news_check_halt_or_offering_blocks(news):
    for final in ({"verdict": "GO"}, {"verdict": "NO"}):
        v = review(final, news)
        assert v["verdict"] == "NO" and v["problems"]


def test_ordinary_red_flags_do_not_block():
    assert review(news=dict(NEWS, red_flags=["Chip stocks are weak today", None]))["verdict"] == "GO"


def test_a_no_stays_a_no_whatever_it_names():
    no = lambda why, **k: review({"verdict": "NO", "rule_broken": why, "reason": "x"}, **k)
    for why in (None, "news and calendar could not be confirmed", "must", "score", "risk", "halt", "offering", "release", "earnings", "Trading halt reported", "Fed decision in 10 minutes", "CPI due",
                "trading suspended", "secondary share sale", "release window not confirmed"):
        v = no(why)
        assert v["verdict"] == "NO" and v["rule_broken"] == why
    assert no("must", grade=dict(GRADE, musts_pass=False))["verdict"] == "NO"          # Python's own checks still rule


def heads(*reached, rows=(), failed=(), **since):
    return dict(rows=list(rows), reached=list(reached), failed=list(failed), since=since)


def test_headlines_come_from_python(monkeypatch):
    asked, unread = [], dict(NEWS, news_source="none")
    monkeypatch.setattr(data, "headlines", lambda t, now: asked.append(t) or heads("TQQQ", "QQQ"))
    assert review(news=unread)["news"]["news_source"] == "news feed"
    assert asked == [["TQQQ", "QQQ"]]
    assert review(news=RuntimeError("timeout"))["verdict"] == "NO"                     # headlines nobody judged don't count
    assert review(news={})["verdict"] == "NO"
    for got in (None, heads("QQQ", failed=["TQQQ"])):                                  # QQQ's news isn't TQQQ's
        monkeypatch.setattr(data, "headlines", lambda t, now, got=got: got)
        assert review(news=unread)["verdict"] == "NO"
        assert review(news=dict(NEWS, news_source="web search only"))["verdict"] == "GO"
    assert set(CFG["tickers"]["bull"] + CFG["tickers"]["inverse"]) <= set(CFG["news"]["underlying"])


def test_news_prompt_says_what_is_missing():
    p = agents.news_prompt("MSTU", "scalp", NOW, CFG, heads("MSTR", failed=["MSTU"], MSTR="2026-12-22 08:00"))
    assert "MSTR list only goes back to 2026-12-22 08:00" in p and "No Yahoo headlines came back for MSTU" in p
    assert "could not be fetched" in agents.news_prompt("MSTU", "scalp", NOW, CFG)
    assert "no listed release" in agents.calendar_note(CFG, NOW)
    assert "out of date" in agents.calendar_note(CFG, dt.datetime(2027, 3, 17, 12, 50, tzinfo=CT))
    assert "due at 13:00" in agents.calendar_note(CFG, dt.datetime(2027, 1, 27, 12, 50, tzinfo=CT))


def test_yahoo_headlines_are_dated_and_failures_are_not_empty_news(monkeypatch):
    row = lambda day, title: {"content": {"pubDate": f"2026-12-{day}T14:00:00Z", "title": title}}
    feeds = {"NVDA": [row(20, "older"), row(22, "today"), row(18, "too old"), row(23, "future"), {"bad": 1}],
             "OLD": [row(10, "x")], "BUSY": [row(22, str(i)) for i in range(50)]}

    class Ticker:
        def __init__(self, t):
            if t == "DOWN":
                raise OSError("offline")
            self.t = t

        def get_news(self, count):
            if self.t == "SLOW":
                time.sleep(0.5)
            return feeds.get(self.t, [])
    monkeypatch.setattr(data.yf, "Ticker", Ticker)
    got = data.headlines(["DOWN", "NVDA"], NOW)
    assert [h["title"] for h in got["rows"]] == ["today", "older"]
    assert (got["reached"], got["failed"], got["since"]) == (["NVDA"], ["DOWN"], {})
    assert data.headlines(["OLD"], NOW)["rows"] == []
    assert data.headlines(["DOWN", "EMPTY"], NOW) is None
    busy = data.headlines(["BUSY"], NOW)
    assert len(busy["rows"]) == 25 and busy["since"] == {"BUSY": "2026-12-22 08:00"}
    t0 = time.monotonic()
    assert data.headlines(["SLOW", "NVDA"], NOW, timeout=0.1)["failed"] == ["SLOW"]
    assert time.monotonic() - t0 < 0.4


def test_wide_spread_is_on_the_ticket():
    push = lambda ask: agents.format_verdict(review(grade=dict(GRADE, quote=dict(bid=50.00, ask=ask))), CFG)
    title, body = push(50.09)
    assert title == "WAIT: TQQQ scalp 10/10, spread 9c (needs 1c)" and "spread was 9 cents when graded" in body
    title, body = push(50.01)
    assert "spread" not in title and body.startswith("Buy ")


def test_retry_does_not_inherit_the_first_attempts_news(monkeypatch):
    feed = [dict(name="WebSearch", ok=True, text="headlines")]
    answers = [("no json", feed), ('{"blocks": []}', [])]
    monkeypatch.setattr(agents, "call_claude", lambda *a: answers.pop(0))
    assert agents.run_claude("x", agents.NEWS_READ)["news_source"] == "none"


def lane2(ok=True, only=None, **k):
    checks = [{"name": n, "pass": ok} for n in only or agents.lane2.CHECKS]
    return dict(price=100, entry=100, stop=95, target=115, checks=checks, **k)


def test_catalyst_needs_real_checks_a_named_catalyst_and_python_sizing():
    go = lambda ver, news=NEWS: review(lane="catalyst", ticker="AAPL", verifier=ver, news=news)
    assert go(lane2())["verdict"] == "GO"
    assert go(lane2("false"))["verdict"] == "NO"
    assert go(lane2(only=["ADX", "RSI"]))["verdict"] == "NO"
    assert go(lane2(), dict(NEWS, catalyst=None))["verdict"] == "NO"
    assert go(lane2(), dict(NEWS, earnings_date="2026-12-28 (after close)"))["verdict"] == "NO"
    assert go(lane2(risk_scale=2, grader="python"))["ticket"]["risk"] <= CFG["catalyst"]["max_risk"]


# ---------- the final risk check ----------
def test_daily_loss_limit_blocks_every_review(monkeypatch):
    for lost, want in ((-99.99, "GO"), (-100.0, "NO"), (float("nan"), "NO")):
        monkeypatch.setattr(agents, "lost_today", lambda day: lost)
        assert review()["verdict"] == want


def test_entry_cutoff_release_and_trial_stop(monkeypatch):
    at = lambda *a: dt.datetime(*a, tzinfo=CT)
    assert review(now=at(2026, 12, 22, 14, 9))["verdict"] == "GO"
    assert review(now=at(2026, 12, 22, 14, 12))["verdict"] == "NO"                  # was allowed until 2:15
    assert review(now=at(2026, 12, 24, 11, 9))["verdict"] == "GO"
    assert review(now=at(2026, 12, 24, 11, 12))["verdict"] == "NO"                  # half day
    assert review(now=at(2027, 1, 27, 12, 50))["verdict"] == "NO"                   # Fed at 1:00
    monkeypatch.setattr(trial, "live_stop", lambda: "lost $500")
    assert review()["verdict"] == "NO"


def test_positions_are_read_again_before_the_verdict(monkeypatch):
    books = [EMPTY, dict(EMPTY, position=[dict(ticker="TQQQ", lane="scalp", shares=1, entry=50, stop=49, target=51)])]
    monkeypatch.setattr(pos, "load", lambda *a: books.pop(0) if len(books) > 1 else books[0])
    v = review(book=None)                                                           # bought while the models answered
    assert v["verdict"] == "NO" and "already held" in v["problems"][0]


def test_three_ideas_cannot_pass_the_600_cap(monkeypatch):
    monkeypatch.setattr(pos, "load", lambda *a: EMPTY)
    v = []
    for t in ("AAPL", "MSFT", "AMZN"):
        v.append(review(lane="catalyst", ticker=t, verifier=lane2()))
        agents.publish(CFG, v[-1], *agents.format_verdict(v[-1], CFG), lambda *a, **k: True, clock=lambda: NOW)
    assert [x["verdict"] for x in v] == ["GO", "GO", "NO"] and "$600" in v[2]["problems"][0]


def test_go_switch_removes_every_ticket(monkeypatch, tmp_path):
    off = dict(CFG, alerts=dict(CFG["alerts"], go_pushes=False))
    v = review(cfg=off)
    title, body = agents.format_verdict(v, off)
    assert v["verdict"] == "GO" and title.startswith("Test only") and "OCO" not in body and "50.05" not in title + body
    agents.publish(off, v, title, body, lambda *a, **k: True)
    assert not (tmp_path / "sent.jsonl").exists()                                    # and nothing to link a fill to
    assert agents.go_off({})                                                         # a missing setting means off
    r = scanner.rules.Result("TQQQ", "bull", 50.0, 8, ticket=dict(shares=79, entry=50.05, stop=49.5, target=50.65))
    assert "50.05" not in scanner.Scanner._heads_up(r, "scalp")[1]


# ---------- market data ----------
TS = pd.Timestamp("2026-12-22 10:00", tz=CT)
BARS = verify.a_trend(CFG, TS)
TEXTS, T_NOW = verify.replies_at(BARS, "TQQQ", CFG, TS)
LAST = {t: float(b["close"].iloc[-1]) for t, b in BARS.items()}


def quotes(ask=None, bid=None, when=T_NOW):
    q = {t: (p, p - 0.01, p) for t, p in LAST.items()}
    if ask:
        q["TQQQ"] = (LAST["TQQQ"], bid or ask - 0.01, ask)
    return verify.raw_quotes(q, when)


def bars_text(t, b):
    return verify.raw_bars(t, b.iloc[-150:])


def test_good_data_passes_the_checks():
    data_checks.check(TEXTS, CFG, "TQQQ", "scalp", T_NOW)


@pytest.mark.parametrize("name,texts", [
    ("future quote", TEXTS[:-1] + [quotes(when=T_NOW + dt.timedelta(hours=1))]),
    ("ask far from the last trade", TEXTS[:-1] + [quotes(ask=LAST["TQQQ"] * 1.02)]),
    ("missing bars", [bars_text("TQQQ", BARS["TQQQ"].drop(BARS["TQQQ"].index[-8:-5]))] + TEXTS[1:]),
    ("no index volume", TEXTS[:1] + [bars_text("SPY", BARS["SPY"].assign(volume=0.0))] + TEXTS[2:]),
    ("negative volume", [bars_text("TQQQ", BARS["TQQQ"].assign(volume=-1.0))] + TEXTS[1:]),
    ("high under low", [bars_text("TQQQ", BARS["TQQQ"].assign(high=1.0))] + TEXTS[1:])])
def test_bad_data_is_refused(name, texts):
    with pytest.raises(lg.DataProblem):
        data_checks.check(texts, CFG, "TQQQ", "scalp", T_NOW)
    v, _, _ = verify.full_path(CFG, texts, "TQQQ", T_NOW)
    assert v["verdict"] == "NO" and v["ticket"] is None


def test_a_bar_with_no_trades_is_not_a_gap():
    d = json.loads(TEXTS[0])
    d["data"]["results"][0]["bars"][-5]["interpolated"] = True                       # sent, but nothing traded
    data_checks.check([json.dumps(d)] + TEXTS[1:], CFG, "TQQQ", "scalp", T_NOW)


def test_unlisted_ticker_and_unknown_vix_are_not_graded():
    assert "isn't on the scalp list" in agents.python_grade(CFG, "AAPL", "scalp", NOW)["data_problem"]
    v = lg.grade_scalp(*lg.parse(TEXTS), CFG, "TQQQ", T_NOW, None)
    assert "VIX" in data_checks.need_vix(v)["data_problem"]                          # tied to live_grades' own note
    assert "data_problem" not in data_checks.need_vix(lg.grade_scalp(*lg.parse(TEXTS), CFG, "TQQQ", T_NOW, 0.0))


# ---------- trade records ----------
@pytest.fixture
def book(tmp_path):
    p = tmp_path / "desk" / "positions.toml"
    p.parent.mkdir()
    pos.add("AAPL", "hold", 10, 100, 90, 120, path=p)
    return p


@pytest.mark.parametrize("px", ["abc", "nan", "inf", "-5", "0"])
def test_a_bad_exit_price_changes_nothing(book, px):
    with pytest.raises(ValueError):
        pos.close("AAPL", px, path=book)
    assert len(pos.load(book)["position"]) == 1 and pos.journal(book) == []


def test_failed_journal_keeps_the_position_and_a_crash_does_not_double_count(book, monkeypatch):
    real = pos.save
    monkeypatch.setattr(pos, "save", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        pos.close("AAPL", 110, path=book)
    monkeypatch.setattr(pos, "save", real)
    pos.close("AAPL", 110, path=book)
    assert [t["pnl"] for t in pos.journal(book)] == [100.0] and pos.load(book)["position"] == []
    pos.add("MSFT", "hold", 1, 100, 0, 0, path=book)
    j = book.parent / "logs" / "trades.jsonl"
    j.chmod(0o400)
    with pytest.raises(OSError):
        pos.close("MSFT", 110, path=book)
    j.chmod(0o600)
    assert len(pos.load(book)["position"]) == 1


def test_twenty_changes_at_once_all_survive(book):
    names = [f"T{chr(65 + i)}" for i in range(20)]
    ts = [threading.Thread(target=pos.add_skip, args=(n, 5), kwargs=dict(path=book)) for n in names]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert {k["ticker"] for k in pos.load(book)["skip"]} == set(names)


def test_notes_with_any_text_can_be_read_back(book):
    note = 'a\\b "quoted"\nnew line'
    pos.add_watch("MU", "above", 800, note, path=book)
    assert pos.load(book)["watch"][0]["note"] == note


def test_bad_fills_are_refused(book):
    for args in (("X", "hold", 0, 10, 0, 0), ("X", "hold", 5, "nan", 0, 0), ("X", "hold", 5, 10, -1, 0), ("X", "hold", 5, 10, 0, 0, "soon")):
        with pytest.raises(ValueError):
            pos.add(*args, path=book)


# ---------- phone, pushes and links ----------
def test_a_sale_is_recorded_while_a_check_is_running(book):
    class S:
        cfg = CFG
    pushes, release = [], threading.Event()
    c = commands.Commands(S(), lambda: NOW, lambda t, b, priority="default": pushes.append(t))
    c.positions_path, c.verdicts_path = book, book.parent / "none.jsonl"
    c.do_check = lambda *a: release.wait(5)
    t = threading.Thread(target=c.handle, args=("check SOXL",))
    t.start()
    time.sleep(0.05)
    c.handle("bought MSFT 50 5 pullback")
    c.handle("sold AAPL 110")                                                        # seconds later, still checking
    release.set()
    t.join()
    assert pushes == ["Logged: bought 5 MSFT @ 50.00 (pullback)", "Logged: sold 10 AAPL @ 110.00"]


def test_only_a_delivered_recent_go_is_linked(tmp_path):
    p = tmp_path / "verdicts.jsonl"
    v = lambda i, **k: dict(dict(review_id=i, ticker="TQQQ", lane="scalp", verdict="GO", time=NOW.isoformat(),
                                 ticket=dict(entry=50, stop=49, target=51, shares=1)), **k)
    p.write_text("\n".join(json.dumps(x) for x in (v("new"), v("old"), v("unsent"))))
    at = lambda secs: NOW - dt.timedelta(seconds=secs)
    signals.mark_sent(v("new"), tmp_path / "sent.jsonl", at(60))
    signals.mark_sent(v("old"), tmp_path / "sent.jsonl", at(600))
    assert signals.recent_go("TQQQ", NOW, p)["review_id"] == "new"                   # newest, not last in the file
    assert signals.recent_go("TQQQ", at(60 - 1800), p)["review_id"] == "new"         # exactly 30:00
    assert signals.recent_go("TQQQ", at(59 - 1800), p) is None                       # 30:01


def test_failed_push_is_retried_and_reported(monkeypatch, tmp_path):
    tries = []

    def down(req, timeout):
        tries.append(1)
        raise OSError("no network")
    monkeypatch.setattr(alerts, "HISTORY", tmp_path / "a.jsonl")
    monkeypatch.setattr(alerts.time, "sleep", lambda s: None)
    monkeypatch.setattr(alerts.urllib.request, "urlopen", down)
    cfg = dict(CFG, alerts=dict(CFG["alerts"], ntfy_topic="a-test-topic"))
    assert alerts.push(cfg, "GO: X", "body") is False and len(tries) == 3
    assert json.loads((tmp_path / "a.jsonl").read_text())["sent"] is False


def test_trial_stop_is_permanent(tmp_path):
    p, d = tmp_path / "positions.toml", tmp_path / "decisions.json"
    j = tmp_path / "logs" / "trades.jsonl"
    j.parent.mkdir()
    row = lambda pnl: json.dumps(dict(action="closed", exit=1, lane="scalp", opened="2026-12-28", date="2026-12-28", pnl=pnl)) + "\n"
    j.write_text(row(-499.99))
    assert LIVE_STOP(p, d) == ""
    j.write_text(row(-500))
    assert "lost $500" in LIVE_STOP(p, d)
    j.write_text(row(-520) + row(60))                                                # won some back before anyone looked
    assert "lost $520" in LIVE_STOP(p, tmp_path / "other.json")
    j.write_text(row(900))                                                           # later winners don't undo it
    assert "lost $500" in LIVE_STOP(p, d)
    d.write_text("{broken")
    assert "can't be read" in LIVE_STOP(p, d)


# ---------- dashboard ----------
def test_other_websites_cannot_use_the_dashboard(tmp_path, monkeypatch):
    import dashboard
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    monkeypatch.setattr(alerts, "HISTORY", tmp_path / "alerts.jsonl")
    cfg = dict(CFG, dashboard=dict(token="secret-key", url="http://my-mac:8765"))
    p, day = tmp_path / "positions.toml", dt.date(2026, 12, 22)
    app = dashboard.App(cfg, positions_path=p, today_fn=lambda: day)

    def post(host="localhost:8765", client="127.0.0.1", path="/api/skip", query={}, cookies={}, **h):
        return app.handle("POST", path, query, {"ticker": "UPS", "csrf": app.csrf}, cookies, client, dict(h, host=host))[0]
    assert post(origin="https://evil.com") == post(origin="null") == 403
    assert post(**{"sec-fetch-site": "cross-site"}) == 403
    assert post(host="evil.com:8765", origin="http://evil.com:8765") == 403           # its name pointed at this Mac
    phone = dict(host="my-mac:8765", client="100.1.1.1")
    assert post(**phone, cookies={"k": "secret-key"}, origin="https://evil.com") == 403
    assert post(**phone, query={"k": "secret-key"}) == 403                            # the key works in GET links only
    assert pos.load(p)["skip"] == []
    assert post(origin="http://localhost:8765") == 200
    assert post(**phone, cookies={"k": "secret-key"}, origin="http://my-mac:8765") == 200
    t = lambda d: {"t": alerts.action_token(cfg, "checked-morning", d)}
    morning = dict(phone, path="/api/checked-morning")
    assert post(**morning, query=t(day)) == 200 and post(**morning, query=t(day - dt.timedelta(days=1))) == 403
    assert post(**phone, query=t(day)) == 403                                         # that token does nothing else
    assert alerts.action_token({}, "checked-morning", day) == ""


def test_key_is_hidden_in_logs():
    import dashboard
    assert dashboard.hide_key('"GET /?k=abc-1&msg=x HTTP/1.1" 303') == '"GET /?k=***&msg=x HTTP/1.1" 303'


def test_dashboard_shows_test_only_without_a_ticket(tmp_path, monkeypatch):
    import dashboard
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    (tmp_path / "verdicts.jsonl").write_text(json.dumps(dict(review(), time=NOW.isoformat(), review_id="r1")) + "\n")
    (tmp_path / "plans.json").write_text(json.dumps({"plans": [dict(id="r1", ticker="TQQQ", state="accepted", day="", risk=1)]}))
    on = dashboard.agent_reviews_html(CFG, NOW.date(), NOW)
    off = dashboard.agent_reviews_html(dict(CFG, alerts=dict(CFG["alerts"], go_pushes=False)), NOW.date(), NOW)
    assert ">GO<" in on and "Ticket:" in on and ">TEST ONLY<" in off and "Ticket:" not in off


# ---------- tracking ----------
def test_missed_alerts_are_listed_once(tmp_path):
    p = tmp_path / "alerts.jsonl"
    alerts.record("AMD near stop", "x", p, sent=False)
    alerts.record("Lists", "x", p)
    assert [a["title"] for a in alerts.missed(p)] == ["AMD near stop"]
    alerts.record(f"{alerts.MISSED}: 1", "x", p)
    alerts.record("GO: TQQQ scalp 8/10, buy 9 @ 50.05", "x", p, sent=False)
    assert [a["title"][:8] for a in alerts.missed(p)] == ["GO: TQQQ"]


def test_the_last_scalp_review_unlocks_by_the_last_scan():
    at = lambda *a: dt.datetime(*a, tzinfo=CT)
    for last_scan in (at(2026, 12, 22, 14, 5, 20), at(2026, 12, 24, 11, 5, 20)):
        b = agents.budget(CFG, last_scan, scanner.review_window(last_scan, CFG))
        assert b["scalp"] == b["scalp_total"]


def test_reviews_taken_at_once_never_pass_the_cap(tmp_path):
    cfg, got = {"agents": {"daily_cap": 5}}, []
    ts = [threading.Thread(target=lambda: got.append(agents.take_slot(cfg, NOW.date(), tmp_path / "u.json")[0])) for _ in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(got) == 5


def test_yesterdays_vix_is_not_todays(monkeypatch):
    import data
    days = pd.DatetimeIndex(["2026-12-18", "2026-12-21"]).tz_localize(CT)
    monkeypatch.setattr(data, "get_bars", lambda *a, **k: {"^VIX": pd.DataFrame(dict(close=[16.0, 20.0]), index=days)})
    assert data.vix_change(NOW) == (None, None)                                       # Dec 22, 10:05
    assert data.vix_change(NOW.replace(hour=8, minute=30)) == (20.0, 25.0)            # before the open it's the latest
    assert data.vix_change(NOW - dt.timedelta(days=1)) == (20.0, 25.0)


def test_scorecard_says_no_data_instead_of_no_fill():
    import scorecard
    idx = pd.date_range("2026-12-22 08:30", periods=78, freq="5min", tz=CT)
    b = pd.DataFrame(dict(open=50.0, high=50.1, low=49.9, close=50.0), index=idx)
    v = dict(time="2026-12-22T10:02:00-06:00", ticker="TQQQ", lane="scalp", verdict="GO",
             ticket=dict(entry=50.0, stop=49.5, target=50.6))
    got = lambda bars: scorecard.evaluate(v, CFG, fetch=lambda *a: bars)["outcome"]
    assert got(b) == "time"
    assert got(b[b.index.time < dt.time(10, 30)]) == got(b.iloc[:0]) == "no data"
    assert got(b.drop(pd.Timestamp("2026-12-22 10:05", tz=CT))) == "no data"          # lost, or nothing traded? Unknown
    hole = b.drop(pd.Timestamp("2026-12-22 10:05", tz=CT))
    quiet = {"TQQQ": {pd.Timestamp("2026-12-22 10:05", tz=CT)}}
    assert scorecard.evaluate(v, CFG, lambda *a: hole, quiet)["outcome"] == "no fill"      # confirmed: nothing traded
    r = scorecard.evaluate(v, CFG, fetch=lambda *a: b.iloc[:0])
    assert scorecard.summary({"a": r})["GO"]["n"] == 0 and "couldn't be checked" in scorecard.text(scorecard.summary({"a": r}))


def test_desk_stats_count_where_setups_drop_out(tmp_path):
    import desk_stats
    end = lambda secs: (NOW + dt.timedelta(seconds=secs)).isoformat()
    v = lambda i, verdict, **k: dict(dict(review_id=i, ticker=i, verdict=verdict, time=NOW.isoformat(), graded_at=end(40),
                                          sent_at=end(60), problems=[], verifier={"musts_pass": True}), **k)
    write = lambda name, rows: (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    write("verdicts.jsonl", [v("a", "GO"), v("b", "GO"), v("c", "NO", problems=["halt"]), v("d", "NO", verifier={})])
    write("sent.jsonl", [dict(review_id="a", sent_at=end(61))])
    write("agent_events.jsonl", [dict(time=NOW.isoformat(), ticker="x", why=w) for w in
                                 ("scanner 6/10, below the 7/10 review bar", "scanner 5/10, below the 7/10 review bar")])
    t = desk_stats.report(NOW.date(), tmp_path)
    assert "under the review bar: 2" in t and "NO, a MUST failed: 1" in t and "NO, a hard limit or the news: 1" in t
    assert "GO: 2, delivered to the phone with a ticket: 1" in t and "final answer: typical 60s" in t
    assert "judged by older code: 2 GO, 2 NO" in t
    assert "Reviewed: 0" in desk_stats.report(NOW.date() + dt.timedelta(days=1), tmp_path)


# ---------- found by the code review of these fixes ----------
def test_a_must_listed_twice_fails_if_either_fails():
    for order in ((False, True), (True, False)):
        twice = lane2(only=["ADX"])["checks"] + [{"name": "SMA", "pass": x} for x in order]
        assert agents.add_up({"checks": twice}, NEWS, NOW.date(), CFG)["musts_pass"] is False


def test_an_impossible_earnings_date_is_a_no():
    v = review(lane="catalyst", ticker="AAPL", verifier=lane2(), news=dict(NEWS, earnings_date="2026-11-31"))
    assert v["verdict"] == "NO" and "no usable date" in v["problems"][0]


def test_only_a_setup_without_data_or_news_is_worth_another_try():
    assert review(news=RuntimeError("down"))["unlucky"] is True
    assert review(grade={"data_problem": "old bars"})["unlucky"] is True
    assert review(news=dict(NEWS, blocks=[{"type": "halt"}]))["unlucky"] is False
    assert review(news=RuntimeError("down"), grade=dict(GRADE, musts_pass=False))["unlucky"] is False
    assert review()["unlucky"] is False


def test_an_unlucky_no_gets_one_more_review(tmp_path, monkeypatch):
    s = scanner.Scanner(CFG, done_path=tmp_path / "d.txt")
    s._start, s.agent_last, seen = (lambda fn: fn()), {}, []
    no = review(news=RuntimeError("down"))
    monkeypatch.setattr(agents, "enabled", lambda cfg: True)
    monkeypatch.setattr(pos, "load", lambda *a: EMPTY)
    monkeypatch.setattr(agents, "review", lambda cfg, t, lane, note, now, **k: seen.append(now) or no)
    monkeypatch.setattr(alerts, "push", lambda *a, **k: True)
    r = scanner.rules.Result("TQQQ", "bull", 50.0, 9, ticket=dict(shares=79, entry=50.05, stop=49.5, target=50.65))
    for i in range(4):
        now = NOW + dt.timedelta(minutes=5 * i)
        if s._should_alert(r, now):
            s.last_alert["TQQQ"] = (now, 9)
            s._send_to_agents(r, "scalp", now)
    assert len(seen) == 2


def test_evening_waits_to_report_what_did_not_arrive(tmp_path, monkeypatch):
    from tests.test_autostart import FakeClock, stubbed
    clock, got = FakeClock(NOW.replace(hour=15, minute=9)), []
    s, _ = stubbed(clock, tmp_path)
    monkeypatch.setattr(agents, "enabled", lambda cfg: False)
    monkeypatch.setattr(alerts.time, "sleep", lambda secs: None)
    online = lambda: clock.t >= NOW.replace(hour=15, minute=20)

    def push(cfg, title, body, **k):
        if online():
            got.append(title)
            alerts.HISTORY.open("a").write(json.dumps(dict(time=clock.t.isoformat(), title=title, body=body)) + "\n")
            return True
        if not title.startswith(alerts.MISSED):
            alerts.HISTORY.open("a").write(json.dumps(dict(time=clock.t.isoformat(), title=title, body=body, sent=False)) + "\n")
        return False
    monkeypatch.setattr(alerts, "push", push)
    s.evening_job = lambda now: [s._push("UPS: closed below the 50 SMA", "exit")] and None      # nothing sends this one again
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "done"
    assert got == [f"{alerts.MISSED}: 1"] and clock.t < NOW.replace(hour=15, minute=30)


def test_a_mistyped_sale_price_is_questioned(book):
    pos.add("TQQQ", "scalp", 73, 54.70, 54.0, 55.4, path=book)
    with pytest.raises(ValueError, match="sure"):
        pos.close("TQQQ", 5.47, path=book)
    assert "TQQQ" in pos.held_tickers(pos.load(book))
    pos.close("TQQQ", 40, path=book, sure=True)
    assert pos.journal(book)[-1]["exit"] == 40


def test_a_stop_from_a_wrong_entry_can_be_undone_but_not_a_real_one(tmp_path):
    p, d = tmp_path / "positions.toml", tmp_path / "decisions.json"
    j = tmp_path / "logs" / "trades.jsonl"
    j.parent.mkdir()
    row = lambda pnl: json.dumps(dict(action="closed", exit=1, lane="scalp", opened="2026-12-28", date="2026-12-28", pnl=pnl)) + "\n"
    j.write_text(row(-3600))
    assert LIVE_STOP(p, d)
    with pytest.raises(ValueError, match="still reach"):
        trial.undo_stop("typed 5.47 for 54.70", p, d)
    j.write_text(row(-520) + row(900))                                               # it was reached, then won back
    with pytest.raises(ValueError, match="still reach"):
        trial.undo_stop("typed 5.47 for 54.70", p, d)
    j.write_text(row(-36))
    trial.undo_stop("typed 5.47 for 54.70", p, d)
    assert LIVE_STOP(p, d) == "" and "typed 5.47" in d.read_text()
    trial.keep(trial.terms(), "stop", {"why": "interim review", "on": "2027-03-22", "by": "review"}, d)
    with pytest.raises(ValueError, match="review"):
        trial.undo_stop("I want to go on", p, d)


def test_a_swing_bought_later_in_the_day_keeps_its_levels(tmp_path):
    v = dict(review_id="s", ticker="AAPL", lane="catalyst", verdict="GO", time=NOW.isoformat(),
             ticket=dict(entry=100.0, stop=95.0, target=115.0, shares=60))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "verdicts.jsonl").write_text(json.dumps(v) + "\n")
    signals.mark_sent(v, tmp_path / "logs" / "sent.jsonl", NOW)

    class S:
        cfg = CFG
    pushes = []
    c = commands.Commands(S(), lambda: NOW + dt.timedelta(hours=1), lambda t, b, priority="default": pushes.append((t, b)))
    c.positions_path, c.verdicts_path = tmp_path / "positions.toml", tmp_path / "logs" / "verdicts.jsonl"
    c.do_bought("AAPL", 100.0)
    assert pushes[-1][0] == "Not logged: AAPL"                                       # the count isn't assumed
    c.do_bought("AAPL", 100.0, 60)
    p = pos.load(c.positions_path)["position"][0]
    assert (p["lane"], p["stop"], p["target"], p.get("signal", "own")) == ("catalyst", 95.0, 115.0, "own")
    assert pos.swing_risk(pos.load(c.positions_path)) == 300.0


def test_a_go_after_an_earlier_sale_still_counts_toward_the_600(monkeypatch, tmp_path):
    def go(t, hhmm):
        at = dt.datetime.fromisoformat(f"2026-12-22T{hhmm}:00-06:00")
        assert desk_store.reserve(tmp_path, dict(id="1", ticker=t, lane="catalyst", risk=300.0), at, lambda: "") == ""
    go("UPS", "11:30")
    log = []
    monkeypatch.setattr(pos, "trades_on", lambda day: log)
    risk = lambda: agents.pending_swing_risk(CFG, "AAPL", NOW.date(), EMPTY)
    log.append(("closed", dict(ticker="UPS", time="09:00:00")))
    log.append(("opened", dict(ticker="UPS", time="08:50:00")))
    assert risk() == 300.0
    log.append(("opened", dict(ticker="UPS", time="11:40:00")))
    assert risk() == 0.0


def test_a_corrected_entry_leaves_no_slippage(book):
    pos.add("TQQQ", "scalp", 73, 64.70, 54.0, 0, path=book)
    pos.remove("TQQQ", "typed 64 for 54", path=book)
    pos.add("TQQQ", "scalp", 73, 54.70, 54.0, 0, path=book)
    assert [t["entry"] for t in pos.opened_trades(book) if t["ticker"] == "TQQQ"] == [54.70]


def test_no_scan_is_skipped_when_a_loop_runs_over():
    at = lambda h, m, s: NOW.replace(hour=h, minute=m, second=s)
    wait = lambda now: scanner.Scanner._seconds_to_next(now, 5, scanner.windows(now, CFG))
    assert (wait(at(10, 5, 5)), wait(at(10, 5, 20)), wait(at(10, 5, 21)), wait(at(10, 4, 50))) == (15, 300, 299, 30)
