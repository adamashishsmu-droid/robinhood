"""Position monitor. Never sells anything: it pushes what to do and you do it on Fidelity.

Intraday (every 5 min): near stop, near target, +1R (move stop to breakeven on
catalyst/pullback swings), price watches.
Evening (after the close): pullback exit on a daily close below the 50 SMA, 15-day
time stop, and an open P&L summary.
"""
import datetime as dt

import positions as pos
import swing


def intraday_alerts(data, prices, cfg, already: set):
    """Return [(key, title, body)] for alerts not yet sent today (keys go in `already`)."""
    m = cfg["monitor"]
    out = []
    for p in data["position"]:
        t, px = p["ticker"], prices.get(p["ticker"])
        if px is None:
            continue
        pnl = (px - p["entry"]) * p["shares"]
        if p["stop"] > 0 and px <= p["stop"] * (1 + m["near_stop_pct"] / 100):
            out.append((f"stop:{t}", f"{t} near stop {p['stop']:.2f}",
                        f"{t} {px:.2f} is within {m['near_stop_pct']}% of the stop. Open P&L ${pnl:+,.2f}. "
                        "Check the OCO is still working on Fidelity."))
        if p["target"] > 0 and px >= p["target"] * (1 - m["near_target_pct"] / 100):
            out.append((f"target:{t}", f"{t} near target {p['target']:.2f}",
                        f"{t} {px:.2f}. Open P&L ${pnl:+,.2f}. The OCO target should fill on its own."))
        risk_ps = p["entry"] - p["stop"]
        if p["lane"] in ("catalyst", "pullback") and risk_ps > 0 and px >= p["entry"] + risk_ps:
            out.append((f"be:{t}", f"{t} +1R: move stop to {p['entry']:.2f}",
                        f"{t} {px:.2f} reached +1R ({p['entry'] + risk_ps:.2f}). Replace the OCO: same target "
                        f"{p['target']:.2f}, stop {p['entry']:.2f} (plain stop). Then run:\n"
                        f"python3 scanner.py --close {t} && python3 scanner.py --add {t} {p['lane']} "
                        f"{p['shares']} {p['entry']} {p['entry']} {p['target']} {p['opened']}"))
    for w in data["watch"]:
        t, px = w["ticker"], prices.get(w["ticker"])
        if px is None:
            continue
        if "above" in w and px >= w["above"]:
            out.append((f"watch:{t}:above", f"{t} above {w['above']}", f"{t} {px:.2f}. {w.get('note', '')}"))
        if "below" in w and px <= w["below"]:
            out.append((f"watch:{t}:below", f"{t} below {w['below']}", f"{t} {px:.2f}. {w.get('note', '')}"))
    fresh = [a for a in out if a[0] not in already]
    already.update(a[0] for a in fresh)
    return fresh


def evening_alerts(data, daily, cfg, today: dt.date, holidays=()):
    """Daily-close checks. `daily` = {ticker: daily bars including today's close}."""
    out, lines = [], []
    for p in data["position"]:
        d = daily.get(p["ticker"])
        if d is None or d.empty:
            continue
        close = float(d["close"].iloc[-1])
        pnl = (close - p["entry"]) * p["shares"]
        lines.append(f"{p['ticker']} ({p['lane']}) {p['shares']} @ {p['entry']:.2f}: close {close:.2f}, "
                     f"P&L ${pnl:+,.2f}, stop {p['stop']:.2f} / target {p['target']:.2f}")
        if p["lane"] == "pullback" and len(d) >= 50:
            sma50 = float(d["close"].rolling(50).mean().iloc[-1])
            if close < sma50:
                out.append((f"{p['ticker']}: closed below 50 SMA, exit",
                            f"{p['ticker']} closed {close:.2f} under its 50 SMA {sma50:.2f}. Pullback rule: "
                            "sell at tomorrow's open (cancel the OCO first), then --close it."))
        if p["lane"] in ("pullback", "catalyst"):
            limit = cfg["pullback"]["time_stop_days"] if p["lane"] == "pullback" else cfg["catalyst"]["time_stop_days"]
            stop_day = swing.add_trading_days(dt.date.fromisoformat(p["opened"]), limit, holidays)
            next_day = swing.add_trading_days(today, 1, holidays)
            if stop_day <= next_day:
                out.append((f"{p['ticker']}: time stop {stop_day}",
                            f"{p['ticker']} hits its {limit}-trading-day time stop on {stop_day}. "
                            f"Sell at the open unless it's at a new high. P&L ${pnl:+,.2f}."))
        if p["lane"] == "scalp":
            out.append((f"{p['ticker']}: scalp still open after the close?",
                        "Scalps should be flat by 2:25. If you sold it, run --close."))
    if lines:
        out.append(("Evening positions", "\n".join(lines) +
                    f"\nOpen swing risk (lanes 2+4): ${pos.swing_risk(data):,.2f} of "
                    f"${cfg['pullback']['combined_risk_cap']:,.0f}"))
    return out
