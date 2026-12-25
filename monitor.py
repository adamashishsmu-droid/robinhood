"""Position monitor. Never sells anything: it pushes what to do and you do it on Fidelity.

Intraday (every 5 min): near stop, near target, +1R (move stop to breakeven on
catalyst/pullback swings), price watches, and big moves in anything you hold
(1/2/3 daily ATRs from yesterday's close, plus a warning when a rally fades).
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
                        f"{p['target']:.2f}, stop {p['entry']:.2f} (plain stop). Then tap Move stop on the dashboard, or run:\n"
                        f"python3 scanner.py --move-stop {t} {p['entry']}"))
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


def move_refs(daily, today):
    """{ticker: (prev_close, atr14)} from daily bars, ignoring today's partial bar."""
    import indicators as ind
    out = {}
    for t, d in daily.items():
        d = d[d.index.date < today]
        if len(d) < 15:
            continue
        out[t] = (float(d["close"].iloc[-1]), float(ind.atr(d, 14).iloc[-1]))
    return out


def move_alerts(data, prices, refs, cfg, already: set, peaks: dict):
    """Big-move alerts for held positions. Fires once per level per day, only the
    highest new level when it jumps. `peaks` keeps each ticker's best move today
    so a rally that gives back `fade_fraction` of it gets one warning."""
    mv = cfg.get("moves", {})
    if not mv.get("enabled", True):
        return []
    steps = sorted(mv.get("atr_steps", [1, 2, 3]))
    fade = mv.get("fade_fraction", 0.5)
    out = []
    seen = set()
    for p in data["position"]:
        t = p["ticker"]
        if t in seen or t not in refs or prices.get(t) is None:
            continue
        seen.add(t)
        shares = sum(q["shares"] for q in data["position"] if q["ticker"] == t)
        cost = sum(q["shares"] * q["entry"] for q in data["position"] if q["ticker"] == t)
        prev, atr = refs[t]
        if atr <= 0:
            continue
        px = prices[t]
        n = (px - prev) / atr
        pct = (px / prev - 1) * 100
        pnl = px * shares - cost
        mine = f"Your {shares} @ {cost / shares:.2f}: P&L ${pnl:+,.2f}."
        hit = [s for s in steps if abs(n) >= s]
        if hit:
            lvl = hit[-1]
            side = "up" if n > 0 else "down"
            key = f"move:{t}:{side}:{lvl}"
            if key not in already:
                # mark lower levels too so they don't fire after a jump
                already.update(f"move:{t}:{side}:{s}" for s in hit if s < lvl)
                word = "rallying" if n > 0 else "dropping"
                out.append((key, f"Big move: {t} {pct:+.1f}% ({n:+.1f} ATR), check with Claude",
                            f"{t} {px:.2f} is {word}: {pct:+.1f}% from yesterday's close {prev:.2f}, "
                            f"{abs(n):.1f}x its normal daily range (ATR {atr:.2f}). {mine}\n"
                            f"send: \"check {t} move\""))
        best = max(peaks.get(t, 0.0), n)
        peaks[t] = best
        if best >= steps[0] and n <= best * (1 - fade):
            key = f"move:{t}:fade"
            if key not in already:
                out.append((key, f"{t} rally fading ({pct:+.1f}% now), check with Claude",
                            f"{t} was up {best:.1f} ATR today, now {n:+.1f} ATR at {px:.2f} "
                            f"({pct:+.1f}%). {mine}\nsend: \"check {t} move\""))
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
                     f"P&L ${pnl:+,.2f}, " + (f"stop {p['stop']:.2f}" if p['stop'] > 0 else "no stop set")
                     + f" / target {p['target']:.2f}")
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
        if p["lane"] == "scalp" and p.get("opened") == today.isoformat():
            # one note on the day it was bought; keeping a scalp overnight is the trader's call
            out.append((f"{p['ticker']}: scalp kept past the close",
                        f"{p['ticker']} is still logged as open. Keeping it on purpose: nothing to do, it "
                        "stays on the evening list with its levels. Sold it: run Sold so the P&L is logged."))
    if lines:
        out.append(("Evening positions", "\n".join(lines) +
                    f"\nOpen swing risk (lanes 2+4): ${pos.swing_risk(data):,.2f} of "
                    f"${cfg['pullback']['combined_risk_cap']:,.0f}"))
    return out


def day_recap(data, prices, refs, todays_alerts, trades, checked, skipped, now, still_to_come):
    """(title, body) for the 2:30 progress notification."""
    def money(x):
        return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"
    shown = [a for a in todays_alerts if not a["title"].startswith(("Scanner test", "Dashboard test", "Today's recap"))]
    kinds = {"Check with Claude": 0, "Big move": 0, "Morning lists": 0, "Flatten": 0}
    for a in shown:
        for k in kinds:
            if a["title"].startswith(k):
                kinds[k] += 1
    lines = [f"ALERTS TODAY ({len(shown)})"]
    lines += [f"{a['time'][11:16]} {a['title']}" for a in reversed(shown)] or ["none"]

    lines += ["", "TRADES TODAY"]
    def trade_line(act, t):
        if act == "opened":
            return f"Bought {t['ticker']} ({t['lane']}) {t['shares']} @ {t['entry']:.2f}"
        if act == "bought_more":
            return f"Bought {t['added']} more {t['ticker']} @ {t['price']:.2f}"
        if act == "sold_part":
            return f"Sold {t['sold']} {t['ticker']} ({t['lane']}) @ {t['exit']:.2f}: {money(t['pnl'])}, {t['shares']} left"
        if act == "adjusted":
            return f"Corrected {t['ticker']} to {t['shares']} shares"
        if act == "stop":
            return f"Moved {t['ticker']} stop {t.get('old_stop', 0):.2f} -> {t['stop']:.2f}"
        if "exit" in t:
            if "pnl_last" in t:
                return f"Sold {t['shares_last']} {t['ticker']} ({t['lane']}) @ {t['exit_last']:.2f}: {money(t['pnl_last'])}, whole trade {money(t['pnl'])}"
            return (f"Sold {t['ticker']} ({t['lane']}) {t['shares']} @ {t['exit']:.2f}: "
                    f"{'-' if t['pnl'] < 0 else '+'}${abs(t['pnl']):,.2f}")
        return f"Closed {t['ticker']} ({t['lane']}) {t['shares']} @ {t['entry']:.2f}"
    tl = [trade_line(act, t) for act, t in trades]
    lines += tl or ["none logged (add fills in the dashboard so the scanner watches them)"]

    lines += ["", "HOLDINGS"]
    open_pnl = day_pnl = 0.0
    for p in data["position"]:
        t, px = p["ticker"], prices.get(p["ticker"])
        if px is None:
            lines.append(f"{t}: no price")
            continue
        pnl = (px - p["entry"]) * p["shares"]
        open_pnl += pnl
        day = ""
        if t in refs:
            prev, atr = refs[t]
            day_pnl += (px - prev) * p["shares"]
            day = f" today {(px / prev - 1) * 100:+.1f}% ({(px - prev) / atr:+.1f} ATR),"
        lines.append(f"{t} {px:.2f}:{day} open P&L {money(pnl)}")
    if data["position"]:
        lines.append(f"Total open P&L {money(open_pnl)} · today's change {money(day_pnl)}")
    else:
        lines.append("none")

    if checked or skipped:
        lines += ["", "Checked today: " + (" ".join(sorted(checked)) or "none") +
                  " · Skipped: " + (" ".join(sorted(skipped)) or "none")]
    lines += ["", "Still to come: " + still_to_come]

    n_checks = kinds["Check with Claude"]
    title = (f"Today's recap: {n_checks} setup{'s' if n_checks != 1 else ''} to check, "
             f"{kinds['Big move']} big move{'s' if kinds['Big move'] != 1 else ''}, "
             f"day {money(day_pnl)}")
    return title, "\n".join(lines)
