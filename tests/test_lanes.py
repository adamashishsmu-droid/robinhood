import datetime as dt

import pandas as pd
import pytest

import monitor
import positions as pos
import scanner
import swing
from tests.helpers import pullback_chart

CFG = scanner.load_cfg()
TODAY = dt.date(2026, 12, 21)
HOL = [dt.date(2026, 12, 25), dt.date(2027, 1, 1)]


def run(d, **kw):
    kw.setdefault("earnings_date", dt.date(2027, 2, 20))
    kw.setdefault("market_ok", True)
    kw.setdefault("sector_ok", True)
    return swing.pullback_checks("TEST", d, CFG, today=TODAY, **kw)


# ---------- lane 4 pullback ----------
def test_clean_pullback_gets_ticket():
    r = run(pullback_chart())
    assert r.musts_pass, r.musts
    t = r.ticket
    assert r.score >= 8
    assert t["risk"] <= 300 and t["cost"] <= CFG["pullback"]["max_position"]
    assert t["risk"] == round(t["shares"] * (t["entry"] - t["stop"]), 2)
    assert t["breakeven_at"] == round(2 * t["entry"] - t["stop"], 2)
    assert (t["target"] - t["entry"]) / (t["entry"] - t["stop"]) >= 1.5
    assert t["stop"] < r.stats["pull_low"]
    text = swing.format_pullback(r, swing.add_trading_days(TODAY, 15, HOL))
    assert "GTC OCO" in text and "plain stop" in text and "2027-01-13" in text


def test_not_turned_up_fails():
    d = pullback_chart().iloc[:-1]                 # stop at yesterday (still falling)
    r = run(d)
    assert "Turned up" in [n for n, ok, _ in r.musts if not ok]
    assert r.ticket is None


def test_earnings_too_close_fails():
    r = run(pullback_chart(), earnings_date=TODAY + dt.timedelta(days=10))
    assert not r.musts_pass and r.ticket is None


def test_unknown_earnings_warns():
    r = run(pullback_chart(), earnings_date=None)
    assert any("Earnings date unknown" in w for w in r.warnings)


def test_downtrend_fails_trend():
    d = pullback_chart()
    d = d.iloc[::-1].copy()
    d.index = pullback_chart().index
    r = run(d)
    assert "Trend" in [n for n, ok, _ in r.musts if not ok]


def test_market_and_sector_cost_points():
    good = run(pullback_chart()).score
    assert run(pullback_chart(), market_ok=False, sector_ok=False).score == good - 2


def test_trading_day_math():
    assert swing.add_trading_days(TODAY, 15, HOL) == dt.date(2027, 1, 13)
    assert swing.trading_days_between(dt.date(2026, 12, 17), TODAY, HOL) == 2


# ---------- positions ----------
@pytest.fixture
def book(tmp_path):
    return tmp_path / "positions.toml"


def test_add_close_roundtrip(book):
    pos.add("muu", "earnings", 60, 16.52, 12.56, 21.48, "2026-12-17", path=book)
    pos.add_watch("MU", "above", 806, "MUU recovery level", path=book)
    data = pos.load(book)
    assert data["position"][0].pop("id")
    assert data["position"][0] == dict(ticker="MUU", lane="earnings", shares=60, entry=16.52,
                                       stop=12.56, target=21.48, opened="2026-12-17")
    assert data["watch"][0]["above"] == 806.0
    with pytest.raises(ValueError):
        pos.add("MUU", "earnings", 1, 1, 1, 1, path=book)
    with pytest.raises(ValueError):
        pos.add("X", "options", 1, 1, 1, 1, path=book)
    pos.close("MUU", 18.40, path=book)
    assert pos.load(book)["position"] == []


def test_swing_risk(book):
    pos.add("AAA", "pullback", 100, 50, 47, 56, path=book)     # $300
    pos.add("BBB", "catalyst", 10, 100, 101, 120, path=book)   # stop above entry: $0
    pos.add("MUU", "earnings", 60, 16.52, 12.56, 21.48, path=book)  # not lanes 2+4
    assert pos.swing_risk(pos.load(book)) == pytest.approx(300)


# ---------- monitor ----------
def book_data():
    return {"position": [
        dict(ticker="AAA", lane="pullback", shares=100, entry=50.0, stop=47.0, target=56.0, opened="2026-12-01"),
        dict(ticker="MUU", lane="earnings", shares=60, entry=16.52, stop=12.56, target=21.48, opened="2026-12-17"),
    ], "watch": [{"ticker": "MU", "above": 806.0, "note": "MUU recovery level"}]}


def test_intraday_alerts_once_per_day():
    sent = set()
    a = monitor.intraday_alerts(book_data(), {"AAA": 53.1, "MUU": 14.84, "MU": 807}, CFG, sent)
    keys = {k for k, _, _ in a}
    assert keys == {"be:AAA", "watch:MU:above"}
    assert "move stop to 50.00" in [t for k, t, _ in a if k == "be:AAA"][0]
    assert monitor.intraday_alerts(book_data(), {"AAA": 53.5, "MU": 810}, CFG, sent) == []


def test_near_stop_and_target():
    a = monitor.intraday_alerts(book_data(), {"AAA": 47.3, "MUU": 21.40}, CFG, set())
    assert {k for k, _, _ in a} == {"stop:AAA", "target:MUU"}


def daily(closes, end=TODAY):
    idx = pd.bdate_range(end=end, periods=len(closes))
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes,
                         "volume": [1e6] * len(closes)}, index=idx)


def test_evening_pullback_exit_and_time_stop():
    closes = [60.0] * 60 + [45.0]                     # closes far under the 50 SMA
    out = monitor.evening_alerts(book_data(), {"AAA": daily(closes), "MUU": daily([14.84] * 61)},
                                 CFG, TODAY, HOL)
    titles = [t for t, _ in out]
    assert any("below 50 SMA" in t for t in titles)
    assert any("time stop 2026-12-22" in t for t in titles)  # Dec 1 + 15 trading days
    summary = dict(out)["Evening positions"]
    assert "MUU (earnings) 60 @ 16.52: close 14.84, P&L $-100.80" in summary


def test_local_toml_overrides(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_bytes((scanner.HERE / "config.toml").read_bytes())
    (tmp_path / "local.toml").write_text('[alerts]\nntfy_topic = "scalps-abc"\n')
    monkeypatch.setattr(scanner, "HERE", tmp_path)
    cfg = scanner.load_cfg()
    assert cfg["alerts"]["ntfy_topic"] == "scalps-abc"
    assert cfg["alerts"]["ntfy_server"] == "https://ntfy.sh"


def test_skip_hides_ticker_until_expiry(tmp_path):
    p = tmp_path / "positions.toml"
    until = pos.add_skip("ups", 7, TODAY, path=p)
    assert until == dt.date(2026, 12, 28)
    book = pos.load(p)
    assert pos.skipped(book, TODAY) == {"UPS"}
    assert pos.skipped(book, dt.date(2026, 12, 28)) == {"UPS"}
    assert pos.skipped(book, dt.date(2026, 12, 29)) == set()
    pos.remove_skip("UPS", path=p)
    assert pos.skipped(pos.load(p), TODAY) == set()


def test_checked_names_hidden_from_morning_list(tmp_path):
    p = tmp_path / "positions.toml"
    until = pos.add_checked(["dis", "csco"], today=TODAY, path=p)     # default: today only
    assert until == TODAY
    book = pos.load(p)
    assert pos.checked(book, TODAY) == {"DIS", "CSCO"}
    assert pos.checked(book, dt.date(2026, 12, 22)) == set()
    pos.remove_checked(path=p)
    assert pos.checked(pos.load(p), TODAY) == set()


# ---------- big-move alerts on held positions ----------
def _book():
    return {"position": [{"ticker": "AMAT", "lane": "hold", "shares": 15, "entry": 401.60,
                          "stop": 0.0, "target": 0.0, "opened": "2026-12-01"}], "watch": []}


def test_move_alert_levels_fire_once_and_skip_jumped_levels():
    refs = {"AMAT": (300.0, 10.0)}
    sent, peaks = set(), {}
    assert monitor.move_alerts(_book(), {"AMAT": 305.0}, refs, CFG, sent, peaks) == []
    a = monitor.move_alerts(_book(), {"AMAT": 321.0}, refs, CFG, sent, peaks)   # +2.1 ATR, jumps past 1
    assert [k for k, _, _ in a] == ["move:AMAT:up:2"]
    assert "+7.0%" in a[0][1] and "P&L $-1,209.00" in a[0][2]
    assert monitor.move_alerts(_book(), {"AMAT": 312.0}, refs, CFG, sent, peaks) == []  # +1.2: level 1 already covered
    f = monitor.move_alerts(_book(), {"AMAT": 309.0}, refs, CFG, sent, peaks)   # gave back > half of 2.1
    assert [k for k, _, _ in f] == ["move:AMAT:fade"]
    d = monitor.move_alerts(_book(), {"AMAT": 289.0}, refs, CFG, sent, peaks)
    assert [k for k, _, _ in d] == ["move:AMAT:down:1"]


def test_move_refs_ignore_todays_bar():
    idx = pd.date_range("2026-11-20", periods=22, freq="B", tz=scanner.CT)
    d = pd.DataFrame({"open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1e6}, index=idx)
    d.iloc[-1, d.columns.get_loc("close")] = 150.0
    today = idx[-1].date()
    prev, atr = monitor.move_refs({"X": d}, today)["X"]
    assert prev == 100.0 and abs(atr - 4.0) < 1e-6


def test_daily_bars_keep_trading_date(monkeypatch):
    import data
    idx = pd.DatetimeIndex(["2026-12-18", "2026-12-21"]).tz_localize("America/New_York")
    raw = pd.DataFrame({"Open": [1.0, 2], "High": [1.0, 2], "Low": [1.0, 2], "Close": [1.0, 2],
                        "Volume": [1.0, 2]}, index=idx)
    monkeypatch.setattr(data, "_history", lambda a: raw)
    d = data.get_bars(["X"], interval="1d")["X"]
    assert list(d.index.date) == [dt.date(2026, 12, 18), dt.date(2026, 12, 21)]
    prev, _ = (float(d["close"].iloc[0]), None)
    assert d[d.index.date < dt.date(2026, 12, 21)]["close"].iloc[-1] == 1.0



def test_day_recap_content(tmp_path):
    p = tmp_path / "positions.toml"
    pos.add("AMAT", "hold", 15, 401.60, 0, 0, "2026-11-20", path=p)
    pos.add("NVDA", "pullback", 10, 100, 95, 110, path=p)
    pos.remove("NVDA", "wrong entry", path=p)
    book = pos.load(p)
    trades = pos.trades_on(dt.date.today(), path=p)
    assert [a for a, _ in trades] == ["opened", "opened", "closed"]
    al = [{"time": "2026-12-21T13:05:00", "title": "Big move: AMAT -5.1% (-0.8 ATR), check with Claude", "body": ""},
          {"time": "2026-12-21T10:20:00", "title": "Check with Claude: SOXL scalp ~7/10", "body": ""},
          {"time": "2026-12-21T14:21:00", "title": "Scanner test", "body": ""}]
    title, body = monitor.day_recap(book, {"AMAT": 311.66}, {"AMAT": (328.26, 21.38)}, al, trades,
                                    {"META"}, {"UPS"}, None, "evening check at 3:10")
    # day change: (311.66 - 328.26) * 15 = -249.00
    assert title == "Today's recap: 1 setup to check, 1 big move, day -$249.00"
    assert "ALERTS TODAY (2)" in body and "Scanner test" not in body
    assert body.index("10:20") < body.index("13:05")                 # oldest first
    assert "Closed NVDA (pullback) 10 @ 100.00" in body
    assert "open P&L -$1,349.10" in body                            # (311.66 - 401.60) * 15
    assert "Checked today: META · Skipped: UPS" in body



def test_downloads_reuse_a_few_threads(monkeypatch):
    """New threads per download leaked open files (Dec 22), so the same workers must be reused."""
    import threading
    import data
    seen = set()

    class Fake:
        def __init__(self, t):
            self.t = t

        def history(self, **k):
            seen.add(threading.get_ident())
            if self.t == "BAD":
                raise OSError("blocked")
            idx = pd.DatetimeIndex(["2026-12-21 09:30"]).tz_localize("America/New_York")
            return pd.DataFrame({c: [1.0] for c in ("Open", "High", "Low", "Close", "Volume")}, index=idx)
    monkeypatch.setattr(data.yf, "Ticker", Fake)
    for _ in range(10):
        out = data.get_bars(["A", "BAD", "B", "C"])
        assert list(out) == ["A", "B", "C"]          # one failure doesn't lose the rest; order kept
    assert len(seen) <= 6 and threading.get_ident() not in seen


def test_evening_scalp_kept_overnight_noted_once():
    book = {"position": [dict(ticker="SOXL", lane="scalp", shares=75, entry=38.135, stop=0.0,
                              target=38.6, opened=TODAY.isoformat())], "watch": []}
    d = {"SOXL": daily([37.65] * 61)}
    first = dict(monitor.evening_alerts(book, d, CFG, TODAY, HOL))
    assert "SOXL: scalp kept past the close" in first
    assert "no stop set" in first["Evening positions"]
    book["position"][0]["opened"] = (TODAY - dt.timedelta(days=1)).isoformat()
    later = dict(monitor.evening_alerts(book, d, CFG, TODAY, HOL))
    assert not any("kept past" in t for t in later) and "SOXL (scalp)" in later["Evening positions"]


def test_stage_timing_line():
    ticks = iter([0.0, 0.5, 2.0])
    st = scanner.Stages(clock=lambda: next(ticks))
    st.mark("5m bars")
    st.mark("vwap")
    assert str(st) == "5m bars 0.5s | vwap 1.5s | total 2.0s"
