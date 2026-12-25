"""Audit steps 12 and 13: who a filing belongs to, and phone or dashboard changes that can't be forged, lost, repeated or
taken out of order. Nothing here reaches the SEC or ntfy. Each test failed on 5babebb unless named a control."""
import datetime as dt
import hashlib
import io
import json
import re
import threading
import urllib.error

import pytest

import commands
import dashboard
import data
import lane2
import live_grades as lg
import positions as pos
from tests.test_commands import CFG, NOW, FakeScanner

DAY = dt.date(2026, 12, 22)


# ---------- step 12: SEC ----------
def submissions(cik, ticker, form="424B5"):
    return {"cik": cik, "tickers": [ticker], "filings": {"files": [], "recent": {
        "form": [form, "8-K", "4"], "filingDate": ["2026-12-21", "2026-12-21", "2026-12-01"], "items": ["", "8.01", ""],
        "accessionNumber": ["0001-26-1", "0001-26-2", "0001-26-3"], "primaryDocument": ["d1.htm", "d2.htm", "d3.xml"],
        "acceptanceDateTime": ["2026-12-21T21:15:00.000Z"] * 3}}}


@pytest.fixture
def sec(monkeypatch, tmp_path):
    """The SEC's site with a contact set up. Raises what `down` says for a matching address."""
    monkeypatch.setattr(data, "SEC_MAP", tmp_path / "sec_tickers.json")
    monkeypatch.setattr(data.time, "sleep", lambda s: None)
    site = {"company_tickers.json": {"0": {"cik_str": 34088, "ticker": "XOM"}}, "CIK0000034088": submissions("34088", "XOM"),
            "d1.htm": "<p>$500,000,000 4.25% Senior Notes due 2031</p>"}
    calls, down = [], {}

    def open_(req, timeout):
        calls.append(req)
        for part, codes in down.items():
            if part in req.full_url and codes:
                raise urllib.error.HTTPError(req.full_url, codes.pop(0), "no", {}, None)
        body = next((v for k, v in site.items() if k in req.full_url), None)
        if body is None:
            raise urllib.error.HTTPError(req.full_url, 404, "no", {}, None)
        return io.BytesIO(body.encode() if isinstance(body, str) else json.dumps(body).encode())
    monkeypatch.setattr(data.urllib.request, "urlopen", open_)
    monkeypatch.setattr(data.settings, "load", lambda: {"sec": {"contact": "desk@example.com"}})
    return dict(site=site, calls=calls, down=down)


ROBINHOOD = [json.dumps({"data": {"symbol": "XOM", "filings": [{"form_type": "4", "cik": "999"}]}})]      # someone else's number


def test_the_secs_own_ticker_list_beats_robinhoods_first_filing(sec):
    assert lane2.company_number(ROBINHOOD, "XOM") == 34088
    lane2.company_number(ROBINHOOD, "XOM")
    assert len(sec["calls"]) == 1 and "desk@example.com" in sec["calls"][0].headers["User-agent"]        # asked once, kept a week


def test_without_a_contact_nothing_about_you_is_sent_and_robinhoods_number_is_checked(sec, monkeypatch):
    monkeypatch.setattr(data.settings, "load", lambda: {})
    assert lane2.company_number(ROBINHOOD, "XOM") == 999
    sec["site"]["CIK0000000999"] = submissions("999", "OTHER")
    with pytest.raises(lg.DataProblem):                                          # the wrong company never passes
        lane2.filings("XOM", 999, DAY)
    assert all(c.headers["User-agent"] == "scanner/1.0" for c in sec["calls"])


@pytest.mark.parametrize("codes,ok", [([429], True), ([503, 429], True), ([429, 429, 429], False), ([403], False)])
def test_a_busy_sec_is_asked_again_and_a_refusal_is_a_no(codes, ok, sec):
    sec["down"]["CIK0000034088"] = list(codes)
    if ok:
        assert lane2.filings("XOM", 34088, DAY - dt.timedelta(days=3))[0] == ("424B5", dt.date(2026, 12, 21))
    else:
        with pytest.raises(lg.DataProblem):
            lane2.filings("XOM", 34088, DAY)


def test_a_filing_keeps_its_number_time_and_document(sec):
    f = lane2.filings("XOM", 34088, DAY - dt.timedelta(days=3))[0]
    assert (f.accession, f.document, f.accepted) == ("0001-26-1", "d1.htm", "2026-12-21T21:15:00.000Z")
    assert f.link == "https://www.sec.gov/Archives/edgar/data/34088/0001261/d1.htm"


@pytest.mark.parametrize("text,kind", [
    ("5.00% Senior Notes due 2030", "bonds"), ("10,000,000 Shares of Common Stock", "shares"),
    ("Convertible Senior Notes due 2030 and shares of common stock issuable upon conversion", "both"),
    ("Common Stock and Warrants to purchase Common Stock", "shares"), ("Prospectus supplement", "unknown"), ("", "unknown")])
def test_what_a_prospectus_sells_is_explained(text, kind):
    assert data.offering_kind(f"<html><b>{text}</b></html>") == kind


def test_a_bond_prospectus_is_still_a_no_with_the_reason(sec):
    filed = lane2.filings("XOM", 34088, DAY - dt.timedelta(days=3))
    assert lane2.sale_notes(filed) == ["424B5 filed 2026-12-21 looks like bonds: https://www.sec.gov/Archives/edgar/data/34088/0001261/d1.htm"]
    del sec["site"]["d1.htm"]
    assert "couldn't be read" in lane2.sale_notes(filed)[0]
    assert "424B5" in lane2.SALE                                                  # the rule itself didn't change


def test_a_hole_in_the_days_behind_the_50_day_average_is_noticed():
    import pandas as pd
    import swing
    hol = CFG["schedule"]["closed_days"]
    days = pd.DatetimeIndex([pd.Timestamp(d, tz="America/Chicago") for d in pd.bdate_range(end=DAY, periods=90) if d.date().isoformat() not in hol])
    d = pd.DataFrame(dict(open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0), index=days)
    lane2.check_days("stock", d, CFG, DAY, lane2.STOCK_DAYS)                       # control
    with pytest.raises(lg.DataProblem):
        lane2.check_days("stock", d.drop(d.index[-35]), CFG, DAY, lane2.STOCK_DAYS)
    assert swing.trading_days_between(lane2.sale_window(CFG, dt.date(2026, 12, 28)), dt.date(2026, 12, 28), hol) == 3


# ---------- step 13: phone ----------
def desk(tmp_path, cfg=CFG):
    said = []
    s = FakeScanner()
    s.cfg = cfg
    c = commands.Commands(s, lambda: NOW, lambda t, b, **k: said.append(t))
    c.positions_path, c.verdicts_path = tmp_path / "positions.toml", tmp_path / "verdicts.jsonl"
    return c, said


SENT = NOW.timestamp()
box = lambda tmp_path: commands.Inbox(tmp_path / "inbox.json")


def test_buy_then_sell_arrive_once_and_in_order(tmp_path):
    c, said = desk(tmp_path)
    b = box(tmp_path)
    assert b.add("1", SENT, "bought TQQQ 50 100") and b.add("2", SENT, "sold TQQQ 51")
    assert not b.add("1", SENT, "bought TQQQ 50 100")                              # ntfy repeats it after a reconnect
    b.work(c)
    assert [x["pnl"] for x in pos.journal(c.positions_path)] == [100.0] and len(said) == 2
    again = box(tmp_path)
    assert again.since == "2" and not again.add("2", SENT, "sold TQQQ 51")
    again.work(c)
    assert len(said) == 2


def test_a_command_received_before_a_crash_is_done_after_it(tmp_path):
    c, said = desk(tmp_path)
    b = box(tmp_path)
    b.add("1", SENT, "bought TQQQ 50 100")
    b.add("2", SENT, "sold TQQQ 51")
    real, c.do_bought = c.do_bought, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        b.work(c)
    c.do_bought = real
    box(tmp_path).work(c)
    assert len(pos.journal(c.positions_path)) == 1 and len(said) == 2


def test_an_old_command_is_refused_out_loud(tmp_path):
    c, said = desk(tmp_path)
    b = box(tmp_path)
    b.add("1", SENT - 3 * 3600, "bought TQQQ 50 100")
    b.work(c)
    assert said == ["Not done: bought TQQQ 50 100"] and pos.load(c.positions_path)["position"] == []


KEYED = dict(CFG, commands=dict(CFG["commands"], key="k3y"))


def signed(text, at=None, key="k3y"):
    at = int(at or SENT)
    return f"{text} #{at} {hashlib.sha256(f'{key} {at} {text}'.encode()).hexdigest()}"


@pytest.mark.parametrize("text", ["bought TQQQ 50 100", signed("bought TQQQ 50 100", key="guess"), signed("bought TQQQ 50 100", SENT - 900),
                                  signed("bought TQQQ 50 100").replace("100 #", "900 #")])
def test_once_a_key_is_set_an_unsigned_change_is_refused(text, tmp_path):
    c, said = desk(tmp_path, KEYED)
    b = box(tmp_path)
    b.add("1", SENT, text)
    b.work(c)
    assert pos.load(c.positions_path)["position"] == [] and said == ["Refused: a change without the right signature"]


def test_a_signed_change_works_once_even_if_someone_replays_it(tmp_path):
    c, said = desk(tmp_path, KEYED)
    b = box(tmp_path)
    b.add("1", SENT, signed("skip UPS 3"))
    assert not b.add("2", SENT, signed("skip UPS 3"))
    b.work(c)
    assert pos.skipped(pos.load(c.positions_path), NOW.date()) == {"UPS"} and len(said) == 1


def test_the_listener_saves_each_command_before_moving_on(tmp_path):
    b, urls, stop = box(tmp_path), [], threading.Event()

    class Opener:
        def open(self, req, timeout):
            urls.append(req)
            if len(urls) > 1:
                stop.set()
                raise OSError
            return io.BytesIO(json.dumps({"event": "message", "id": "m7", "time": int(SENT), "message": "sold TQQQ 51"}).encode())
    cfg = {"commands": {"topic": "desk-cmd-x", "token": "tk_1"}, "alerts": {"ntfy_server": "https://ntfy.sh"}}
    commands.listen(cfg, b.receive, stop=stop, opener=Opener(), sleep=lambda s: None, since=b.since)
    assert urls[1].full_url.endswith("since=m7") and urls[0].headers["Authorization"] == "Bearer tk_1"
    assert [r["text"] for r in box(tmp_path).waiting()] == ["sold TQQQ 51"]


def test_a_failure_does_not_repeat_what_a_provider_said(tmp_path):
    c, _ = desk(tmp_path)
    said = []
    c.push = lambda t, b, **k: said.append(b)
    c.do_status = lambda: (_ for _ in ()).throw(OSError("https://ntfy.sh/secret-topic refused"))
    c.handle("status")
    assert "secret-topic" not in said[0] and "OSError" in said[0]


# ---------- step 13: dashboard ----------
def app(tmp_path):
    return dashboard.App(dict(CFG, dashboard={"token": "abc", "url": "http://desk.example"}), positions_path=tmp_path / "positions.toml",
                         today_fn=lambda: DAY, market=type("M", (), {"get": lambda *a: ({}, {}), "vix": lambda s: (None, None)})())


def test_a_change_needs_the_pages_own_token(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    a = app(tmp_path)
    post = lambda form, **h: a.handle("POST", "/api/skip", {}, dict(ticker="UPS", **form), {"k": "abc"}, "100.64.0.9", h)[0]
    assert post({}) == 403 and post({"csrf": "guess"}) == 403 and pos.load(tmp_path / "positions.toml")["skip"] == []
    page = a.page()
    token = re.search(r"name=csrf value='?([\w-]+)", page).group(1)
    assert page.count("method=post") == page.count("name=csrf")                    # every form carries it
    assert post({"csrf": token}, origin="http://evil.example", host="desk.example") == 403
    assert post({"csrf": token}) == 200 and token not in dashboard.hide_key(f"GET /?csrf={token}")


def test_the_dashboard_listens_only_on_this_mac_and_its_private_address(monkeypatch):
    found = {"desk.tail.example": "100.101.102.103", "me.example": "93.184.216.34"}
    monkeypatch.setattr(dashboard.socket, "gethostbyname", lambda h: found.get(h, h))
    where = lambda url: dashboard.addresses({"dashboard": {"url": url}})
    assert where("") == ["127.0.0.1"] and where("http://desk.tail.example:8765") == ["127.0.0.1", "100.101.102.103"]
    assert where("http://192.168.1.20:8765") == ["127.0.0.1", "192.168.1.20"]
    for public in ("http://me.example:8765", "http://0.0.0.0:8765"):
        assert where(public) == ["127.0.0.1"]
