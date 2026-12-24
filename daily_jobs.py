"""The once-a-day jobs: lane 4 pullback scans, the morning lane 2/3 lists, the evening check."""
import datetime as dt
import logging

import data
import monitor
import positions as pos
import swing

log = logging.getLogger("scanner")
SECTOR_ETFS = sorted(set(data.SECTOR_ETF.values()))


def _universe(cfg, held):
    ex = set(cfg["swing"]["exclude"]) | held
    return [t for t in cfg["swing"]["universe"] if t not in ex]


def _market_ok(daily, cfg):
    vix, _ = data.vix_change()
    idx_ok = all(t in daily and swing.above_sma20(daily[t]) for t in cfg["market"]["index_etfs"])
    vix_ok = vix is not None and vix < cfg["pullback"]["vix_max"]
    return idx_ok and vix_ok, vix


def pullback_scan(cfg, today, holidays=(), watchlist_mode=False):
    """Returns (tickets, near_misses, lines). tickets: [(SwingResult, title, body)].

    watchlist_mode (evening): list names that pass every MUST except "Turned up",
    with tomorrow's trigger price (today's high)."""
    book = pos.load()
    held = pos.held_tickers(book)
    names = _universe(cfg, held | pos.skipped(book, today))
    daily = data.get_daily(names + cfg["market"]["index_etfs"] + SECTOR_ETFS)
    mkt_ok, vix = _market_ok(daily, cfg)
    log.info("pullback scan: %d names, market ok %s (VIX %s)", len(names), mkt_ok, vix)

    tickets, watch, lines = [], [], []
    open_pullback = any(p["lane"] == "pullback" for p in book["position"])
    open_risk = pos.swing_risk(book)
    for t in names:
        d = daily.get(t)
        if d is None:
            continue
        r = swing.pullback_checks(t, d, cfg, market_ok=mkt_ok, today=today)
        fails = [n for n, ok, _ in r.musts if not ok]
        if watchlist_mode and fails == ["Turned up"]:
            watch.append(f"{t} {r.price:.2f}: turns up if it trades above {float(d['high'].iloc[-1]):.2f} "
                         f"(20 SMA {r.stats['sma20']:.2f}, T1 {r.stats['swing_high']:.2f})")
            continue
        if not r.musts_pass:
            lines.append(f"{t:5s} fail {','.join(fails)}")
            continue
        earn = data.next_earnings(t)
        sec = data.sector_etf(t)
        sector_ok = swing.above_sma20(daily[sec]) if sec in daily else None
        r = swing.pullback_checks(t, d, cfg, earnings_date=earn, market_ok=mkt_ok,
                                  sector_ok=sector_ok, today=today)
        lines.append(f"{t:5s} {'PASS ' + str(r.score) + '/10' if r.musts_pass else 'fail earnings'}")
        if not (r.musts_pass and r.ticket and r.score >= cfg["pullback"]["min_score"]):
            continue
        if open_pullback:
            r.warnings.append("A pullback swing is already open (one at a time): no ticket, FYI only.")
        room = cfg["pullback"]["combined_risk_cap"] - open_risk
        risk_ps = r.ticket["entry"] - r.ticket["stop"]
        if r.ticket["risk"] > room:
            n = int(max(0, room) // risk_ps)
            r.warnings.append(f"Lanes 2+4 risk cap: ${open_risk:,.0f} already open, so size cut to {n} shares.")
            r.ticket.update(shares=n, risk=round(n * risk_ps, 2),
                            reward=round(n * (r.ticket["target"] - r.ticket["entry"]), 2),
                            cost=round(n * r.ticket["entry"], 2))
        if r.ticket["shares"] < 1 or open_pullback:
            watch.append(f"{t} qualifies ({r.score}/10) but is blocked: " + " ".join(r.warnings))
            continue
        stop_day = swing.add_trading_days(today, cfg["pullback"]["time_stop_days"], holidays)
        title = (f"{t} pullback swing {r.score}/10 - buy {r.ticket['shares']} @ {r.ticket['entry']:.2f}")
        tickets.append((r, title, swing.format_pullback(r, stop_day)))
    # One pullback swing at a time: send only the best; list the rest.
    tickets.sort(key=lambda x: (x[0].score, (x[0].ticket["target"] - x[0].ticket["entry"]) /
                                (x[0].ticket["entry"] - x[0].ticket["stop"])), reverse=True)
    for r, _, _ in ([] if watchlist_mode else tickets[1:]):
        watch.append(f"{r.ticker} also qualifies ({r.score}/10, buy near {r.ticket['entry']:.2f}); "
                     "one pullback at a time, so only the best was sent.")
    if watchlist_mode:
        watch += [f"{r.ticker} turned up today ({r.score}/10): the 8:50 scan re-checks it tomorrow."
                  for r, _, _ in tickets]
        tickets = []
    return tickets[:1], watch, lines


def morning_lists(cfg, today):
    """Lane 2 candidates (technicals pass, catalyst unchecked) and lane 3 upcoming earnings."""
    book = pos.load()
    names = _universe(cfg, pos.held_tickers(book) | pos.skipped(book, today) | pos.checked(book, today))
    daily = data.get_daily(names)
    cands, earn_list = [], []
    for t in names:
        d = daily.get(t)
        if d is None:
            continue
        s = swing.catalyst_technicals(t, d, cfg)
        trending = swing.uptrend(d)
        if not (s or trending):
            continue
        e = data.next_earnings(t)
        days = (e - today).days if e else None
        if e and days is not None and 0 <= days <= cfg["earnings"]["days_ahead"] and trending:
            earn_list.append((days, f"{t} {float(d['close'].iloc[-1]):.2f}: earnings {e} ({days}d), in an uptrend"))
        if s and (days is None or days > cfg["catalyst"]["earnings_buffer_days"]):
            cands.append((s["adx"], f"{t} {s['price']:.2f}: ADX {s['adx']:.0f}, RSI {s['rsi']:.0f}, "
                                    f"20 SMA {s['sma20']:.2f}, ATR {s['atr']:.2f}"
                                    + ("" if e else " (earnings date unknown)")))
    cands = [c for _, c in sorted(cands, reverse=True)[:cfg["catalyst"]["max_names"]]]
    earn_list = [c for _, c in sorted(earn_list)]
    return cands, earn_list


def evening(cfg, today, holidays=()):
    book = pos.load()
    tickers = sorted(pos.held_tickers(book))
    daily = data.get_daily(tickers, period="6mo") if tickers else {}
    return monitor.evening_alerts(book, daily, cfg, today, holidays)
