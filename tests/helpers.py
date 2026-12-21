import datetime as dt

import numpy as np
import pandas as pd


def pullback_chart(end=dt.date(2026, 12, 21), seed=3):
    """~120 sessions: steady advance, a 4-day dip toward the 20 SMA on lighter volume,
    then today trades above yesterday's high."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=end, periods=120)
    n_up = 113
    close = list(100 + np.cumsum(0.8 + rng.normal(0, 0.3, n_up)))
    for _ in range(6):                       # pullback (6 sessions incl. yesterday)
        close.append(close[-1] - 1.2)
    close.append(close[-1] + 1.8)            # today: trades above yesterday's high
    close = np.array(close[:120])
    df = pd.DataFrame(index=idx)
    df["close"] = close
    df["open"] = np.r_[close[0], close[:-1]]
    df["high"] = df[["open", "close"]].max(axis=1) + 0.4
    df["low"] = df[["open", "close"]].min(axis=1) - 0.4
    vol = np.full(120, 3_000_000.0)
    vol[n_up:n_up + 6] = 1_800_000.0
    df["volume"] = vol
    return df[["open", "high", "low", "close", "volume"]]
