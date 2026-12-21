"""Alpaca VWAP/volume math, fed with Robinhood's real SOXL 5-min bars from Dec 21 2026
as the 'SIP' truth and a 3% slice of them as 'IEX'. Robinhood's VWAP at 12:52 CT: 42.495."""
import datetime as dt
import json
from pathlib import Path

import pytest

import alpaca

CT = dt.timezone(dt.timedelta(hours=-6))
RAW = json.loads((Path(__file__).parent / "soxl_5m_2026-12-21.json").read_text())
CFG = {"alpaca": {"key_id": "k", "secret_key": "s"}}


def as_alpaca(scale=1.0):
    out = []
    for b in RAW:
        h, l, c = float(b["high_price"]), float(b["low_price"]), float(b["close_price"])
        out.append(dict(t=b["begins_at"], o=float(b["open_price"]), h=h, l=l, c=c,
                        v=b["volume"] * scale, vw=(h + l + c) / 3))
    return out


def fake_fetch(params):
    feed = params["feed"]
    end = dt.datetime.fromisoformat(params["end"].replace("Z", "+00:00"))
    bars = as_alpaca(1.0 if feed == "sip" else 0.03)
    bars = [b for b in bars if dt.datetime.fromisoformat(b["t"].replace("Z", "+00:00")) < end]
    # split into two pages to exercise pagination
    if "page_token" not in params:
        return {"bars": {"SOXL": bars[:20]}, "next_page_token": "p2"}
    return {"bars": {"SOXL": bars[20:]}, "next_page_token": None}


def test_vwap_matches_robinhood():
    open_ = dt.datetime(2026, 12, 21, 8, 30, tzinfo=CT)
    now = dt.datetime(2026, 12, 21, 12, 55, 20, tzinfo=CT)
    r = alpaca.vwap_and_volume(CFG, ["SOXL"], open_, now, fetch=fake_fetch)["SOXL"]
    assert r["vwap"] == pytest.approx(42.495, abs=0.02)
    assert r["scale"] == pytest.approx(1 / 0.03, rel=1e-6)
    # at 12:55 the last completed 5-min bar is the 12:50 bar (121,766 shares in the fixture)
    assert r["bar_volume"] == pytest.approx(121_766, rel=1e-6)
    r = alpaca.vwap_and_volume(CFG, ["SOXL"], open_, now - dt.timedelta(minutes=5), fetch=fake_fetch)["SOXL"]
    assert r["bar_volume"] == pytest.approx(378_305, rel=1e-6)      # 12:45 bar


def test_disabled_without_keys():
    assert not alpaca.enabled({})
    assert not alpaca.enabled({"alpaca": {"key_id": "", "secret_key": ""}})
    assert alpaca.enabled(CFG)


def test_failure_falls_back():
    def boom(params):
        raise OSError("network down")
    open_ = dt.datetime(2026, 12, 21, 8, 30, tzinfo=CT)
    assert alpaca.vwap_and_volume(CFG, ["SOXL"], open_, open_ + dt.timedelta(hours=2), fetch=boom) == {}
