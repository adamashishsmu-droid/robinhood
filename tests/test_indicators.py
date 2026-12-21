"""Check the indicator math against Robinhood's own values for TQQQ at the 12:15 CT
5-min bar on Dec 21 2026 (bars from Dec 18 12:00 CT onward, same window the chat used).

Robinhood reported: EMA9 53.6848, EMA20 53.6123, ADX14 15.77, RSI14 54.85,
MACD hist 0.0383 / 0.0331 / 0.0265, VWAP 53.728 (at 12:22 on 1-min bars).
"""
import json
from pathlib import Path

import pandas as pd
import pytest

import indicators as ind

FIX = Path(__file__).parent / "tqqq_5m_2026-12-21.json"


@pytest.fixture(scope="module")
def bars():
    raw = json.loads(FIX.read_text())
    df = pd.DataFrame({
        "open": [float(b["open_price"]) for b in raw],
        "high": [float(b["high_price"]) for b in raw],
        "low": [float(b["low_price"]) for b in raw],
        "close": [float(b["close_price"]) for b in raw],
        "volume": [float(b["volume"]) for b in raw],
    }, index=pd.to_datetime([b["begins_at"] for b in raw]).tz_convert("America/Chicago"))
    return df


def test_ema(bars):
    assert ind.ema(bars["close"], 9).iloc[-1] == pytest.approx(53.6848, abs=0.01)
    assert ind.ema(bars["close"], 20).iloc[-1] == pytest.approx(53.6123, abs=0.02)


def test_rsi(bars):
    assert ind.rsi(bars["close"]).iloc[-1] == pytest.approx(54.85, abs=1.5)


def test_macd_hist(bars):
    hist = ind.macd(bars["close"])["hist"].iloc[-3:].tolist()
    for got, want in zip(hist, [0.0383, 0.0331, 0.0265]):
        assert got == pytest.approx(want, abs=0.006)


def test_adx(bars):
    assert ind.adx(bars).iloc[-1] == pytest.approx(15.77, abs=2.0)


def test_vwap(bars):
    # 5-min typical-price VWAP vs Robinhood's 1-min VWAP: should be within a few cents
    assert ind.session_vwap(bars).iloc[-1] == pytest.approx(53.728, abs=0.03)
