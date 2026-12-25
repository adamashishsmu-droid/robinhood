"""One command that shows the desk works, from raw data to the final push. Read-only: it sends
nothing, spends no Claude usage and leaves positions and logs alone.

    python3 verify.py      every check (a few seconds); exits 1 if any fails

It also breaks things on purpose (old bars, a missing quote, rules that don't match the settings)
and fails if the desk doesn't notice.
"""
import contextlib
import datetime as dt
import json
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pandas as pd

import agents
import lane2
import live_grades as lg
import research_store as store
import scalp_backtest as sb
import settings
import trial

HERE = Path(__file__).resolve().parent
EMPTY_BOOK = {"position": [], "watch": [], "skip": [], "checked": []}


class Skip(Exception):
    pass


def rules_text_problems(text, cfg):
    """Settings whose value isn't in RULES.md (what you and the agents read)."""
    s, p, c = cfg["scalp"], cfg["pullback"], cfg["catalyst"]
    lane = lambda n: text.split(f"## Lane {n}")[1].split("\n## ")[0]
    want = {1: [f"no more than {s['max_pct_above_vwap']:g}% above it", f"ADX(14) at least {s['min_adx']:g}",
                f"at most {s['max_spread_pct']:g}% or 1 cent ({s['max_spread_cents_under_50']} cents for stocks under $50)",
                f"RSI {s['rsi_low']}-{s['rsi_high']}", f"relative volume at least {s['min_relvol']:g}x",
                f"no more than {s['max_target_atr']:g} ATR away", f"risk up to ${s['max_risk']:g}",
                f"target +{s['target_pct']:g}%", f"ask + {s['entry_cushion'] * 100:.0f} cents",
                f"{s['min_score']}/10 to trade", f"after 1:00 CT {s['score_after']}/10",
                f"need {s['strict_score']}/10 all day", *s["strict_tickers"],
                f"lost ${s['daily_loss_limit']:g}"],
            2: [f"RSI {c['rsi_low']}-{c['rsi_high']}", f"within {c['support_atr']:g} ATR of support", f"{c['max_run']} or more higher closes",
                f"in the last {c['offering_days']} trading days", f"stop {c['stop_atr']:g} daily ATR below", f"target {c['target_r']:g}x the risk",
                *lane2.SALE, f"daily ADX at least {c['min_adx']:g}", f"about ${c['max_risk']:g} risk", f"{c['time_stop_days']}-day time stop",
                f"to {c['time_stop_days']} trading days out", f"{c['min_score']}/10 to trade"],
            4: [f"within {p['near_sma20_pct']:g}% of the 20 SMA", f"ADX at least {p['min_adx']:g}",
                f"RSI {p['rsi_low']}-{p['rsi_high']}", f"at least {p['min_r_to_t1']:g}R to the first target",
                f"{p['stop_atr_min']:g}-{p['stop_atr_max']:g} ATR", f"VIX below {p['vix_max']:g}",
                f"${p['max_risk']:g} risk", f"{p['time_stop_days']}-trading-day time stop"]}
    bad = [f"lane {n}: {w!r} not found" for n, words in want.items() for w in words if w not in lane(n)]
    everywhere = [f"no more than ${p['combined_risk_cap']:g} open risk", f"VIX up more than {cfg['market']['vix_spike_pct']:g}%",
                  f"in the {cfg['calendar']['quiet_minutes_before']} min before a scheduled release"]
    return bad + [f"{w!r} not found" for w in everywhere if w not in text]


# ---------- a saved day, replayed as Robinhood would send it ----------
def raw_bars(ticker, bars, interval="5minute"):
    rows = [dict(begins_at=t.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"), open_price=repr(b.open), high_price=repr(b.high),
                 low_price=repr(b.low), close_price=repr(b.close), volume=b.volume)
            for t, b in zip(bars.index, bars.itertuples())]
    return json.dumps({"data": {"results": [{"symbol": ticker, "interval": interval, "bars": rows}]}})


def raw_quotes(quotes, when):
    stamp = when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    return json.dumps({"data": {"results": [{"symbol": t, "quote": dict(
        last_trade_price=repr(last), bid_price=repr(bid), ask_price=repr(ask), venue_bid_time=stamp, state="active")}
        for t, (last, bid, ask) in quotes.items()]}})


def replies_at(bars, ticker, cfg, ts):
    """Raw replies as of the moment the bar starting at ts closed: price at that close, 1 cent spread."""
    now = ts + pd.Timedelta(minutes=5)
    names = [ticker] + cfg["market"]["index_etfs"]
    cut = {t: bars[t].loc[:ts] for t in names}
    last = {t: float(b["close"].iloc[-1]) for t, b in cut.items()}
    return ([raw_bars(t, b.iloc[-sb.WINDOW:]) for t, b in cut.items()]
            + [raw_quotes({t: (p, p - 0.01, p) for t, p in last.items()}, now)]), now.to_pydatetime()


def same_grade(bars, cfg, tickers, bars_each=12):
    """Grade the newest saved bars both ways, live and backtest. Returns (compared, differences)."""
    n, bad = 0, []
    market = sb.market_by_time({t: bars[t].iloc[-(sb.WINDOW + 90):] for t in cfg["market"]["index_etfs"]}, cfg)
    for t in tickers:
        b = bars[t]
        noon = max(i for i, ts in enumerate(b.index) if ts.hour < 12)
        piece = b.iloc[noon - bars_each - sb.WINDOW:noon + 60]
        for rec in sb.ticker_records((t, sb.sides(cfg)[t], piece, market, cfg))[:bars_each]:
            texts, now = replies_at(bars, t, cfg, rec[1])
            v = lg.grade_scalp(*lg.parse(texts), cfg, t, now, 0.0)
            ok = {c["name"]: c["pass"] for c in v["checks"]}
            live = (v["market"], v["score"], ok["VWAP"], ok["EMA"], ok["ADX"], round(v["price"], 6))
            n += 1
            if live != (*rec[2:7], round(rec[7], 6)):
                bad.append(f"{t} {rec[1]:%m-%d %H:%M}: live {live}, backtest {rec[2:8]}")
    return n, bad


def fake_team(prompt, tools, model, timeout, builtin=""):
    if "News and catalyst" in prompt:
        return {"red_flags": [], "blocks": [], "news_source": "web search only", "summary": "verify",
                "checked": {"halt": "clear", "offering": "clear", "release": "clear"}}
    return {"verdict": "GO", "score": 10, "reason": "verify"}


@contextlib.contextmanager
def offline(vix=(16.0, 0.0)):
    """An empty desk in a temporary folder: no real positions, losses, logs, headlines or VIX."""
    import data
    import positions as pos
    keep = agents.LOGS, data.vix_change, agents.lost_today, trial.live_stop, data.headlines, agents.record_problems, pos.load, pos.trades_on
    with tempfile.TemporaryDirectory() as tmp:
        agents.LOGS, data.vix_change, data.headlines = Path(tmp), lambda *a, **k: vix, lambda *a, **k: None
        agents.lost_today, trial.live_stop, agents.record_problems = lambda day: 0.0, lambda: "", lambda: []
        pos.load, pos.trades_on = lambda *a: EMPTY_BOOK, lambda *a: []
        try:
            yield Path(tmp)
        finally:
            (agents.LOGS, data.vix_change, agents.lost_today, trial.live_stop, data.headlines, agents.record_problems, pos.load,
             pos.trades_on) = keep


def full_path(cfg, texts, ticker, now, change=lambda t: t, vix=(16.0, 0.0), send_at=None):
    """Raw replies -> agents.python_grade -> risk -> verdict -> publish, with a fake phone and nothing saved in logs/.
    Returns (verdict, title, body); with send_at, also what the fake phone got."""
    cfg = dict(cfg, alerts=dict(cfg["alerts"], go_pushes=True))
    with offline(vix):
        grader = lambda c, t, lane, n: agents.python_grade(c, t, lane, n, fetch=lambda *a: change(texts), clock=lambda: now)
        v = agents.review(cfg, ticker, "scalp", "verify", now, runner=fake_team, book=EMPTY_BOOK, grader=grader)
        title, body = agents.format_verdict(v, cfg, "2:25")
        if not send_at:
            return v, title, body
        got = []

        def phone(title, body, ready=None, result=None, **k):
            why = ready() if ready else ""
            if why:
                result["stopped"] = why
                return False
            got.append(title + "\n" + body)
            return True
        agents.publish(cfg, v, title, body, phone, clock=lambda: send_at)
        return v, title, body, got


def a_trend(cfg, end):
    """Made-up bars for SPY, QQQ and TQQQ that pass every scalp check."""
    import numpy as np
    days = [d for d in pd.bdate_range(end=end.date(), periods=3)]
    idx = pd.DatetimeIndex([t for d in days for t in pd.date_range(f"{d.date()} 08:30", periods=78, freq="5min", tz=lg.CT)])
    idx = idx[idx <= pd.Timestamp(end)]
    out = {}
    for k, t in enumerate(["TQQQ"] + cfg["market"]["index_etfs"]):
        close = 50 + np.cumsum(0.03 + np.random.default_rng(1).normal(0, 0.04, len(idx)))
        b = pd.DataFrame(dict(open=np.r_[close[0], close[:-1]], close=close), index=idx)
        b["high"], b["low"], b["volume"] = b.max(axis=1) + 0.03, b.min(axis=1) - 0.03, 300_000.0
        b.iloc[-1, b.columns.get_loc("volume")] = 500_000.0
        out[t] = b[["open", "high", "low", "close", "volume"]]
    return out


# ---------- the checks ----------
def check_tests(cfg):
    out = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=HERE, capture_output=True, text=True)
    line = (out.stdout.strip().splitlines() or ["no output"])[-1]
    assert out.returncode == 0, line
    return line


def check_rules_text(cfg):
    text = (HERE / "RULES.md").read_text()
    bad = rules_text_problems(text, cfg)
    assert not bad, "; ".join(bad)
    wrong = dict(cfg, scalp=dict(cfg["scalp"], rsi_high=cfg["scalp"]["rsi_high"] + 3))
    assert rules_text_problems(text, wrong), "a mismatched rule wasn't noticed"
    return "RULES.md matches config.toml, and a planted mismatch was caught"


def check_path(cfg):
    ts = pd.Timestamp("2026-12-22 10:00", tz=lg.CT)
    texts, now = replies_at(a_trend(cfg, ts), "TQQQ", cfg, ts)
    v, title, _ = full_path(cfg, texts, "TQQQ", now)
    k = v["ticket"]
    assert v["verdict"] == "GO" and title.startswith("GO: TQQQ scalp"), f"a clean setup gave: {title}"
    off_title, off_body = agents.format_verdict(v, dict(cfg, alerts=dict(cfg["alerts"], go_pushes=False)))
    assert off_title.startswith("Test only") and "OCO" not in off_body, "a ticket got through with GO alerts off"
    assert k["risk"] <= cfg["scalp"]["max_risk"] and k["cost"] <= cfg["scalp"]["max_position"], k
    assert k["target"] == round(k["entry"] * (1 + cfg["scalp"]["target_pct"] / 100), 2), k
    return f"raw data to push: {title}"


def check_faults(cfg):
    ts = pd.Timestamp("2026-12-22 10:00", tz=lg.CT)
    bars = a_trend(cfg, ts)
    texts, now = replies_at(bars, "TQQQ", cfg, ts)
    old_quote = raw_quotes({t: (50.0, 49.99, 50.0) for t in bars}, now - dt.timedelta(minutes=10))
    faults = {"old bars": [raw_bars("TQQQ", bars["TQQQ"].iloc[:-6])] + texts[1:], "missing quote": texts[:-1],
              "old quote": texts[:-1] + [old_quote], "missing SPY bars": texts[:1] + texts[2:], "no data at all": []}
    for name, broken in faults.items():
        v, _, _ = full_path(cfg, broken, "TQQQ", now)
        assert v["verdict"] == "NO" and v["ticket"] is None and v["verifier"].get("data_problem"), f"{name} wasn't blocked"
    v, _, _ = full_path(cfg, texts, "TQQQ", now, vix=(None, None))
    assert v["verdict"] == "NO" and "VIX" in v["verifier"]["data_problem"], "a grade without VIX wasn't blocked"
    late = now.replace(hour=14, minute=30)
    ok, _ = lg.entry_window(late, cfg)
    assert not ok, "an entry after 2:10 wasn't blocked"
    return "blocked: " + ", ".join(faults) + ", no VIX, entry after 2:10"


def check_sending(cfg):
    ts = pd.Timestamp("2026-12-22 10:00", tz=lg.CT)
    texts, now = replies_at(a_trend(cfg, ts), "TQQQ", cfg, ts)
    send = lambda **k: full_path(cfg, texts, "TQQQ", now, send_at=now + dt.timedelta(**k))[3]
    fresh = send(seconds=10)
    assert len(fresh) == 1 and fresh[0].startswith("GO") and "OCO" in fresh[0], fresh
    for name, late in (("2.5 minutes later", dict(seconds=150)), ("after the last entry", dict(hours=4, minutes=30))):
        got = send(**late)
        assert len(got) == 1 and got[0].startswith("WAIT") and "OCO" not in got[0], f"a ticket went out {name}"
    return "a fresh ticket goes out whole; an old one, or one after the last entry, doesn't"


def check_same_grade(cfg):
    bars, _ = store.load_bars()
    if not bars:
        raise Skip("no saved bars on this computer")
    n, bad = same_grade(bars, cfg, ["TQQQ", "SOXL", "MSTU", "SQQQ"])
    assert n and not bad, f"{len(bad)} of {n} differ, e.g. {bad[:2]}"
    return f"live and backtest grades agree on {n} real bars"


def check_backtest(cfg):
    f = store.ARCHIVE / "scalp_58d_original" / "records.csv.gz"
    if not f.exists():
        raise Skip("the original test isn't on this computer")
    if trial.frozen_problem(cfg, trial.terms()):
        raise Skip("the rules changed, so the old result no longer applies")
    s = sb.summarize(sb.read_records(f), cfg, (1,))["live rules"]["1c"]
    assert (s["n"], round(s["avg_r"], 3)) == (1090, 0.058), s
    return "the Dec 22 scalp test reproduces: 1,090 trades at +0.058R after 1c"


def check_settings(cfg):
    bad = settings.problems(cfg)
    assert not bad, "; ".join(bad)
    broken = dict(cfg, calendar=dict(cfg["calendar"], events=["2027-13-01 07:30"]))
    assert settings.problems(broken), "a planted bad date wasn't caught"
    return "dates, limits and tickers in config.toml can be read"


def check_trial(cfg):
    bad = trial.frozen_problem(cfg, trial.terms())
    assert not bad, bad
    return f"scalp rules are still {trial.terms()['scalp_version']}"


def check_corrected(cfg):
    """Rebuilds the corrected test from the saved bars, which takes a minute or two."""
    import scalp_backtest
    bars, _ = store.load_bars()
    if not bars:
        raise Skip("no saved bars on this computer")
    if trial.frozen_problem(cfg, trial.terms()):
        raise Skip("the rules changed, so the old result no longer applies")
    records = scalp_backtest.build_records(store.up_to(bars, dt.date(2026, 12, 22)), cfg)
    s = scalp_backtest.summarize(records, cfg, (1,))["live rules"]["1c"]
    assert (s["n"], round(s["avg_r"], 3)) == (1073, 0.076), s
    return "the corrected scalp test reproduces: 1,073 trades at +0.076R after 1c"


CHECKS = (check_tests, check_settings, check_rules_text, check_path, check_faults, check_sending, check_same_grade, check_backtest, check_trial)
RESEARCH = (check_same_grade, check_backtest, check_corrected, check_trial)       # python3 verify.py --research


def main():
    import logging
    logging.disable(logging.CRITICAL)
    cfg = tomllib.loads((HERE / "config.toml").read_text())
    failed = 0
    research = "--research" in sys.argv[1:]
    for check in RESEARCH if research else CHECKS:
        name = check.__name__[6:].replace("_", " ")
        try:
            print(f"OK    {name}: {check(cfg)}", flush=True)
        except Skip as e:
            failed += research                          # before a permanent decision, a skipped check isn't enough
            print(f"SKIP  {name}: {e}", flush=True)
        except Exception as e:
            failed += 1
            print(f"FAIL  {name}: {type(e).__name__}: {e}", flush=True)
    gap = agents.calendar_gap(cfg, dt.date.today())
    if gap:
        print("NOTE  " + gap)
    print("\nAll good." if not failed else f"\n{failed} failed.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
