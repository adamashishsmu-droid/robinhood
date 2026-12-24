"""Claude agents that review scanner alerts on Robinhood data and send GO / NO verdicts.

They run with `claude -p` on this Mac (your Claude plan, no extra bill) and can only READ:
every call uses --permission-mode dontAsk (anything not approved is refused), an explicit list of
read-only tools, and a block list of every order/cancel/alert/watchlist tool. They never trade.

  Technical scanner (scanner.py, Python)  -> flags a possible setup every 5 min
  Grader (live_grades.py) -> scalps and pullbacks: an agent fetches Robinhood data, Python grades it
  Verifier agent       -> lane 2 only: a model re-grades it, Python adds up the score
  News & catalyst agent -> news, SEC/earnings dates, catalyst (lane 2 needs one)
  Risk manager (Python) -> shares, $ risk, caps, same-stock rule (math is never left to a model)
  Orchestrator agent   -> GO 8/10 + ticket, or NO + the reason
  Market brief agent   -> 8:35 CT market conditions
  Performance agent    -> short review after the evening check

  python3 agents.py --review UPS pullback     run a review now (prints; add --push to send)
  python3 agents.py --brief                   market brief now
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import logging
import math
import os
import re
import shutil
import subprocess
from pathlib import Path

import positions as pos
import rules
import signals

HERE = Path(__file__).parent
LOGS = HERE / "logs"
log = logging.getLogger("scanner")

RH = "mcp__claude_ai_robinhood__"
AV = "mcp__claude_ai_Alpha_Vantage_MCP_Server__"

# read-only tools each agent may use
MARKET_READ = [RH + t for t in (
    "get_equity_quotes", "get_equity_technical_indicators", "get_equity_historicals",
    "get_index_quotes", "get_index_historicals", "get_indexes", "get_earnings_calendar",
    "get_earnings_results", "get_equity_fundamentals")]
NEWS_READ = [RH + "get_equity_quotes", RH + "get_earnings_calendar", RH + "get_earnings_results", RH + "get_equity_analyst_ratings",
             RH + "get_sec_filing_index", AV + "NEWS_SENTIMENT", AV + "EARNINGS_CALENDAR", "WebSearch"]

# never allowed, even if someone adds them to a list above by mistake
BLOCKED = [RH + t for t in (
    "place_equity_order", "place_option_order", "place_crypto_order", "place_advanced_order",
    "review_equity_order", "review_option_order", "review_advanced_order", "preview_crypto_order",
    "cancel_equity_order", "cancel_option_order", "cancel_crypto_order", "cancel_advanced_order",
    "exercise_option", "cancel_option_exercise", "decline_trade_approval",
    "create_alert", "update_alert", "delete_alert", "mark_alerts_read",
    "add_to_watchlist", "remove_from_watchlist", "create_watchlist", "update_watchlist",
    "add_option_to_watchlist", "remove_option_from_watchlist", "follow_watchlist", "unfollow_watchlist",
    "create_scan", "update_scan_config", "update_scan_filters",
    "add_legend_drawing", "add_legend_indicator", "create_legend_custom_indicator",
    "update_legend_custom_indicator", "update_legend_drawing", "update_legend_indicator",
    "delete_legend_drawing", "remove_legend_indicator", "set_legend_chart_settings",
    "get_accounts", "get_bank_accounts", "get_banking_transactions", "get_portfolio")]

BASE = ("You are part of a trading desk's review team. The trader is in Central time and places every "
        "order by hand on Fidelity. You never place, change or cancel orders and never suggest doing it "
        "through a tool. Recompute every number yourself; never guess a value you could not fetch "
        "(say it's missing). Use Robinhood data. Reply with ONE JSON object and nothing else.")


def claude_path():
    return shutil.which("claude") or str(Path.home() / ".local/bin/claude")


def parse_json(text):
    """The last {...} object in a model reply."""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    for m in reversed(list(re.finditer(r"\{", text))):
        try:
            return json.loads(text[m.start():text.rindex("}") + 1])
        except ValueError:
            continue
    raise ValueError("no JSON in reply")


def call_claude(prompt, tools, model="sonnet", timeout=240, builtin=""):
    """One locked-down headless Claude call. Returns (reply text, raw tool replies).
    Each tool reply is {"name", "ok", "text"}, exactly as the tool sent it."""
    allowed = [t for t in tools if t not in BLOCKED]
    cmd = [claude_path(), "-p", prompt, "--model", model, "--permission-mode", "dontAsk",
           "--tools", builtin, "--no-session-persistence", "--output-format", "stream-json", "--verbose",
           "--append-system-prompt", BASE]
    if allowed:
        cmd += ["--allowedTools", ",".join(allowed)]
    cmd += ["--disallowedTools", ",".join(BLOCKED)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                         stdin=subprocess.DEVNULL, cwd=str(HERE))
    if out.returncode != 0:
        raise RuntimeError(f"claude exited {out.returncode}: {out.stderr.strip()[:200]}")
    final, names, replies = None, {}, []
    for ln in out.stdout.splitlines():
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if "result" in e or e.get("type") == "result":
            final = e
        content = (e.get("message") or {}).get("content") if e.get("type") in ("assistant", "user") else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                names[b["id"]] = b["name"]
            elif b.get("type") == "tool_result":
                c = b.get("content")
                text = c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [] if isinstance(x, dict))
                replies.append(dict(name=names.get(b.get("tool_use_id"), "?"), ok=not b.get("is_error"), text=text))
    if final is None:
        raise RuntimeError("claude sent no result")
    if final.get("is_error"):
        raise RuntimeError(str(final.get("result"))[:200])
    return final.get("result"), replies


FEED_DOWN = re.compile(r'rate.?limit|requests? per (day|minute|second)|"(Information|Note|Error Message)"', re.I)


def news_status(replies):
    """What the news check really reached: "news feed", "web search only" or "none"."""
    good = {r["name"] for r in replies if r["ok"] and r["text"].strip() and not
            (r["name"].startswith(AV) and FEED_DOWN.search(r["text"][:600]))}
    return ("news feed" if AV + "NEWS_SENTIMENT" in good else
            "web search only" if "WebSearch" in good else "none")


def run_claude(prompt, tools, model="sonnet", timeout=240, builtin="", _retry=True):
    """One call whose reply is a JSON object. A reply with no JSON gets one retry that asks for the
    JSON only. News calls also get "news_source", read from the tool replies, not the model."""
    text, replies = call_claude(prompt, tools, model, timeout, builtin)
    retried = None                       # what a retry reached, when there was one
    try:
        out = parse_json(text)
    except ValueError:
        log.warning("agent reply had no JSON%s: %s", ", retrying" if _retry else "",
                    str(text)[:300].replace("\n", " "))
        if not _retry:
            raise
        out = run_claude(prompt + "\n\nReply with ONLY the JSON object described above, nothing else.",
                         tools, model, timeout, builtin, _retry=False)
        retried = out.get("news_source") if isinstance(out, dict) else None
    if AV + "NEWS_SENTIMENT" in tools and isinstance(out, dict):
        rank = ("none", "web search only", "news feed").index
        out["news_source"] = max(retried or "none", news_status(replies), key=rank)     # never the model's claim
    return out


# ---------- daily budget (paced so reviews last the whole day) ----------
def _usage_file():
    return LOGS / "agent_usage.json"


def _usage(today, path=None):
    try:
        u = json.loads(Path(path or _usage_file()).read_text())
        if u.get("date") == today.isoformat():
            u.setdefault("by_kind", {})
            return u
    except (OSError, ValueError):
        pass
    return {"date": today.isoformat(), "count": 0, "by_kind": {}}


def used_today(today=None, path=None):
    return _usage(today or dt.date.today(), path)["count"]


def budget(cfg, now, window=None):
    """How many reviews each kind may have used by `now`.
    window = (start, end) of the scalp window; scalp reviews unlock evenly across it."""
    a = cfg.get("agents", {})
    cap = a.get("daily_cap", 18)
    ideas = a.get("idea_reviews", 3)
    reserve = a.get("swing_reserve", 3)
    burst = a.get("scalp_burst", 2)
    scalp_total = max(0, cap - ideas - reserve)
    frac = 1.0
    if window:
        start, end = window
        span = (end - start).total_seconds()
        frac = 0.0 if now <= start else 1.0 if now >= end or span <= 0 else (now - start).total_seconds() / span
    scalp_now = min(scalp_total, burst + math.floor(round((scalp_total - burst) * frac, 9)))
    return {"cap": cap, "idea": ideas, "scalp": scalp_now, "scalp_total": scalp_total, "swing_reserve": reserve}


def take_slot(cfg, today=None, path=None, kind="swing", now=None, window=None):
    """(True, "") and counts one if a review is allowed, else (False, "cap" | "paced").
    Kinds: scalp (paced across the scalp window), swing (pullback/catalyst), idea (morning ideas)."""
    today = today or dt.date.today()
    u = _usage(today, path)
    b = budget(cfg, now or dt.datetime.now(), window)
    used = u["by_kind"].get(kind, 0)
    if u["count"] >= b["cap"]:
        return False, "cap"
    if kind == "scalp" and used >= b["scalp"]:
        return False, "cap" if used >= b["scalp_total"] else "paced"
    if kind == "idea" and used >= b["idea"]:
        return False, "cap"
    u["count"] += 1
    u["by_kind"][kind] = used + 1
    p = Path(path or _usage_file())
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(u))
    return True, ""


def next_scalp_slot(cfg, used, window):
    """When the next scalp review unlocks (datetime) or None if the day's scalp budget is spent."""
    if not window:
        return None
    a = cfg.get("agents", {})
    b = budget(cfg, window[0], window)
    total, burst = b["scalp_total"], a.get("scalp_burst", 2)
    if used >= total or total <= burst:
        return None
    # smallest frac with burst + floor((total-burst)*frac) > used
    need = (used - burst + 1) / (total - burst)
    start, end = window
    return start + (end - start) * max(0.0, min(1.0, need)) + dt.timedelta(seconds=1)


def log_event(ticker, lane, why, now, path=None):
    """Setups the agents did not review (below threshold, repeat, paced, limit) for the dashboard."""
    try:
        p = Path(path or LOGS / "agent_events.jsonl")
        p.parent.mkdir(exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps({"time": now.isoformat(), "ticker": ticker, "lane": lane, "why": why}) + "\n")
    except OSError:
        pass


def info_only(cfg, lane):
    """True for a lane with no proven edge: its setups are shown but never pushed as something to buy."""
    return lane == "pullback" and not cfg.get("alerts", {}).get("pullback_go", False)


# ---------- risk manager (Python, never a model) ----------
def risk_ticket(cfg, lane, entry, stop, target, book, ticker, risk_scale=1.0):
    """Shares, dollar risk and the hard limits. Returns (ticket or None, problems list)."""
    problems = []
    lc = {"scalp": cfg["scalp"], "pullback": cfg["pullback"], "catalyst": cfg.get("catalyst")}.get(lane)
    if lane == "catalyst" and lc and "max_risk" not in lc:
        lc = None
    if lc is None:
        return None, [f"no sizing rules for lane {lane}"]
    if not (entry and stop and entry > stop > 0):
        return None, [f"bad entry/stop ({entry}/{stop})"]
    if lane == "scalp":
        target = round(entry * (1 + cfg["scalp"]["target_pct"] / 100), 2)
    if not (target and target > entry):
        return None, [f"bad target ({target})"]
    held = {p["ticker"]: p["lane"] for p in book["position"]}
    if ticker in held:
        problems.append(f"{ticker} is already held in the {held[ticker]} lane")
    risk_ps = entry - stop
    shares = min(math.floor(round(lc["max_risk"] * risk_scale / risk_ps, 6)), math.floor(round(lc["max_position"] / entry, 6)))
    if shares < 1:
        return None, problems + ["position size rounds to 0 shares"]
    risk = round(shares * risk_ps, 2)
    reward = round(shares * (target - entry), 2)
    if lane in ("pullback", "catalyst"):
        if lane == "pullback" and any(p["lane"] == "pullback" for p in book["position"]):
            problems.append("a pullback swing is already open (one at a time)")
        open_risk = pos.swing_risk(book)
        cap = cfg["pullback"]["combined_risk_cap"]
        if open_risk + risk > cap:
            problems.append(f"lanes 2+4 risk would be ${open_risk + risk:,.2f} (cap ${cap:,.0f})")
        if lane == "pullback" and reward < cfg["pullback"]["min_r_to_t1"] * risk:
            problems.append(f"only {reward / risk:.1f}R to target (needs {cfg['pullback']['min_r_to_t1']}R)")
    return dict(shares=shares, entry=round(entry, 2), stop=round(stop, 2), target=round(target, 2),
                risk=risk, reward=reward, cost=round(shares * entry, 2)), problems


# ---------- the agents ----------
def lane_rules(lane):
    key = {"scalp": "Lane 1", "catalyst": "Lane 2", "earnings": "Lane 3", "pullback": "Lane 4"}.get(lane, "")
    text = (HERE / "RULES.md").read_text()
    parts = re.split(r"\n(?=## )", text)
    keep = [p for p in parts if p.startswith("## Market check") or p.startswith(f"## {key}")
            or p.startswith("## Across all lanes")]
    return "\n".join(keep)


def verifier_prompt(ticker, lane, scanner_note, now):
    tf = "5-minute bars for today's session" if lane == "scalp" else "daily bars (several months back)"
    return f"""Re-grade this possible {lane} setup on Robinhood data. Time now: {now:%Y-%m-%d %H:%M} CT.
Ticker: {ticker}. The rules scanner (rough Yahoo data) said: {scanner_note}

Rules (MUST = all must pass; GRADE = each miss costs ~1 point; score out of 10):
{lane_rules(lane)}

Fetch what you need with the Robinhood tools ({tf}; VWAP for scalps; SPY/QQQ and VIX for the market check).
Propose entry (scalp: ask + 0.05; swing: price + 0.05), a stop that follows the rules, and a target.
JSON: {{"price": number, "score": int, "musts_pass": bool,
 "checks": [{{"name": str, "kind": "MUST"|"GRADE", "value": str, "pass": bool}}],
 "entry": number, "stop": number, "target": number, "summary": "one sentence"}}"""


def release_rule(cfg, now):
    """The desk's written release rule (RULES.md), with today's listed release times."""
    c = (cfg or {}).get("calendar", {})
    mins = c.get("quiet_minutes_before", 15)
    today = [e[11:] for e in c.get("events", []) if e.startswith(f"{now:%Y-%m-%d}")]
    listed = f" Today's listed release times (CT): {', '.join(today)}." if today else ""
    return (f"a major scheduled release (CPI, jobs report, Fed decision) or a release listed in the "
            f"desk calendar starting within the next {mins} minutes.{listed} Minor reports (home sales, "
            f"sentiment surveys, regional Fed data) and releases already out do not break this rule")


def calendar_gap(cfg, today, days=21):
    """A warning when no release is listed for the next 3 weeks (CPI, jobs and the Fed are never that far apart), since the 15-minute rule then does nothing."""
    events = (cfg or {}).get("calendar", {}).get("events", [])
    end = today + dt.timedelta(days=days)
    if any(today <= dt.date.fromisoformat(e[:10]) <= end for e in events):
        return ""
    return (f"Release calendar: nothing listed through {end:%b} {end.day}. If CPI, jobs or a Fed decision is due, "
            "add it under [calendar] in config.toml, or the no-entry rule can't work.")


def news_prompt(ticker, lane, now, cfg=None):
    need = ("Lane 2 REQUIRES a named catalyst within about a week (product, guidance, sector news, "
            "conference). Past news does not count." if lane == "catalyst" else
            "Look for anything that makes this a bad trade right now: earnings soon, a halt, an offering, "
            f"a downgrade, {release_rule(cfg, now)}.")
    return f"""News and catalyst check for {ticker} ({lane} lane). Time now: {now:%Y-%m-%d %H:%M} CT.
{need}
Use Alpha Vantage NEWS_SENTIMENT (last 3 days), the Robinhood earnings calendar, and web search if needed.
JSON: {{"catalyst": str or null, "catalyst_date": str or null, "earnings_date": str or null,
 "sentiment": "positive"|"neutral"|"negative"|"unknown", "red_flags": [str], "summary": "one sentence"}}"""


def orchestrator_prompt(ticker, lane, now, verifier, news, ticket, problems, min_score, cfg=None):
    return f"""You are the orchestrator. Decide GO or NO for {ticker} ({lane}) at {now:%H:%M} CT.
The desk's rule: every MUST passed + score >= {min_score} + no risk problems = GO. Follow it mechanically.
NO only when a MUST failed, the score is below {min_score} (don't round a 7 up to an 8), the risk manager
lists a problem, or a red flag breaks a written rule: earnings inside the lane's buffer, a trading halt,
an offering, {release_rule(cfg, now)}, or (lane 2) no real catalyst within about a week.
Softer worries (setup looks marginal, momentum fading, modest volume, small scalp target) are NOT a reason
for NO: give GO and mention them in the reason so the trader can weigh them.

Verifier (Robinhood data; its score and checks are final): {json.dumps(verifier)}
News & catalyst: {json.dumps(news)}
Risk manager (exact math, trust these numbers): ticket={json.dumps(ticket)} problems={json.dumps(problems)}

JSON: {{"verdict": "GO"|"NO", "score": int, "rule_broken": "the written rule that failed, or null",
 "reason": "one or two short sentences a trader can act on"}}"""


def add_up(verifier):
    """Score a model-graded lane from its own list of checks: 10 minus one per failed GRADE."""
    checks = [c for c in verifier.get("checks", []) if isinstance(c, dict)]
    musts = [c for c in checks if c.get("kind") == "MUST"]
    grades = [c for c in checks if c.get("kind") == "GRADE"]
    return dict(verifier, model_score=verifier.get("score"),
                score=10 - sum(not c.get("pass") for c in grades) if grades else 0,
                musts_pass=bool(musts) and all(c.get("pass") for c in musts))


def model_grade(cfg, ticker, lane, scanner_note, now, runner):
    a = cfg.get("agents", {})
    ask = lambda: runner(verifier_prompt(ticker, lane, scanner_note, now), MARKET_READ,
                         a.get("model", "sonnet"), a.get("timeout_seconds", 240))
    v = ask()
    if not v.get("price"):                 # data hiccup: one retry before grading on nothing
        log.info("verifier got no data for %s, retrying once", ticker)
        v = ask()
    return add_up(v)


def review(cfg, ticker, lane, scanner_note, now, runner=run_claude, book=None, scanner_score=None,
           signal_id=None, source="manual", grader=None):
    """Full team review. Returns a dict with verdict, score, reason, ticket, details.
    Scalps and pullbacks are graded in Python on Robinhood data (live_grades.py)."""
    a = cfg.get("agents", {})
    book = book or pos.load()
    signal_id = signal_id or signals.new_id(ticker, lane, now)
    if grader is None and lane in ("scalp", "pullback"):
        import live_grades
        grader = live_grades.grade
    with cf.ThreadPoolExecutor(2) as ex:
        fv = (ex.submit(grader, cfg, ticker, lane, now) if grader else
              ex.submit(model_grade, cfg, ticker, lane, scanner_note, now, runner))
        fn = ex.submit(runner, news_prompt(ticker, lane, now, cfg), NEWS_READ,
                       a.get("news_model", "haiku"), a.get("timeout_seconds", 240), "WebSearch")
        verifier = fv.result()
        try:
            news = fn.result()
        except Exception as e:
            news = {"summary": f"news check failed: {e}", "red_flags": ["news check failed"], "news_source": "none"}
    ticket, problems = risk_ticket(cfg, lane, verifier.get("entry"), verifier.get("stop"),
                                   verifier.get("target"), book, ticker, verifier.get("risk_scale", 1.0))
    min_score = (rules.needed_score(now, cfg, ticker=ticker) if lane == "scalp"
                 else cfg["pullback"]["min_score"])
    score = int(verifier.get("score") or 0)      # always the added-up score, never the orchestrator's
    if verifier.get("data_problem"):
        ticket, problems = None, [f"not graded: {verifier['data_problem']}"]
        final = {"verdict": "NO", "reason": f"No usable data, so there is no grade: {verifier['data_problem']}. "
                                            "Try the check again in a minute."}
    else:
        final = runner(orchestrator_prompt(ticker, lane, now, verifier, news, ticket, problems, min_score, cfg), [],
                       a.get("model", "sonnet"), a.get("timeout_seconds", 240))
    verdict = str(final.get("verdict", "NO")).upper()
    rules_met = bool(verifier.get("musts_pass")) and score >= min_score and not problems and bool(ticket)
    # code has the last word on hard rules, whatever the model said
    if verdict == "GO" and not rules_met:
        verdict = "NO"
        final["reason"] = (final.get("reason", "") + " (overruled: a hard rule failed)").strip()
    # and on the 8/10 rule: rules met and no written rule named as broken = GO (lane 2's catalyst stays judgment)
    elif verdict == "NO" and rules_met and lane != "catalyst" and not final.get("rule_broken"):
        verdict = "GO"
        final["reason"] = (final.get("reason", "") + " (GO by the 8/10 rule: every MUST passed, no rule broken; "
                           "the concerns above are notes)").strip()
    out = dict(ticker=ticker, lane=lane, verdict=verdict, score=score, reason=final.get("reason", ""),
               ticket=ticket, problems=problems, verifier=verifier, news=news, time=now.isoformat(),
               scanner_score=scanner_score, signal_id=signal_id, source=source,
               rule_version=signals.rule_version(cfg, lane), commit=signals.commit(),
               sent_at=dt.datetime.now(now.tzinfo).isoformat())
    try:
        LOGS.mkdir(exist_ok=True)
        with open(LOGS / "verdicts.jsonl", "a") as f:
            f.write(json.dumps(out) + "\n")
    except OSError:
        pass
    return out


def format_verdict(v, cfg, flat_by=None):
    """(title, body) for the push."""
    t, lane = v["ticker"], v["lane"]
    k = v.get("ticket")
    fails = [c["name"] for c in v["verifier"].get("checks", []) if not c.get("pass")]
    if v["verdict"] == "GO" and k:
        info = info_only(cfg, lane)
        title = (f"Info only: {t} {lane} {v['score']}/10, passes the rules (unproven)" if info else
                 f"GO: {t} {lane} {v['score']}/10, buy {k['shares']} @ {k['entry']:.2f}")
        if v.get("news", {}).get("news_source") == "none":
            title += " (news not checked)"
        how = "MARGIN, marketable limit" if lane == "scalp" else "limit, GTC OCO"
        lines = [f"Not a buy signal: {lane}s failed the test on new stocks. Levels if you take it anyway: "
                 f"{k['shares']} shares @ {k['entry']:.2f}. Cost ${k['cost']:,.2f}." if info else
                 f"Buy {k['shares']} {t} @ {k['entry']:.2f} ({how}). Cost ${k['cost']:,.2f}.",
                 f"OCO: target {k['target']:.2f} / stop {k['stop']:.2f} (plain stop, not stop-limit).",
                 f"Risk ${k['risk']:,.2f} · reward ${k['reward']:,.2f}."]
        if lane == "scalp":
            lines.append("Buy only if the spread is 1 cent right now. Use the limit, don't chase: "
                         "no fill in about a minute, let it go.")
            if flat_by:
                lines.append(f"Place the OCO within 60 s. Flat by {flat_by} CT.")
    else:
        title = f"NO: {t} {lane} {v['score']}/10"
        lines = []
    lines.append(v.get("reason", ""))
    if fails:
        lines.append("Failed: " + ", ".join(fails[:6]))
    lines += [f"Note: {x}" for x in v["verifier"].get("notes", [])[:3]]
    n = v.get("news", {})
    if n.get("news_source") == "none":
        lines.append("News not checked: both the news feed and web search failed. Look at the headlines first.")
    elif n.get("news_source") == "web search only":
        lines.append("News: web search only (the news feed was down).")
    if n.get("catalyst"):
        lines.append(f"Catalyst: {n['catalyst']}" + (f" ({n['catalyst_date']})" if n.get("catalyst_date") else ""))
    if n.get("earnings_date"):
        lines.append(f"Earnings: {n['earnings_date']}")
    lines += [f"Flag: {f}" for f in v.get("problems", []) + n.get("red_flags", [])][:4]
    lines.append(f'Agents use Robinhood data. Second look: send "check {t} {lane}" to Claude.')
    return title, "\n".join(x for x in lines if x)


# ---------- daily agents ----------
def market_brief(cfg, now, runner=run_claude):
    """(title, body, ideas). ideas: up to 3 [{"ticker", "why"}] with a fresh, specific catalyst today."""
    prompt = f"""Morning market brief for {now:%A %Y-%m-%d} at {now:%H:%M} CT, for a trader running scalps and swings.
Fetch SPY, QQQ (vs their 20-day SMA and prior close), VIX level and change, and today's scheduled US economic
releases (web search). Note anything that should make the desk more careful today.
Also name up to 3 US stocks with a FRESH, specific catalyst today or this week (activist stake, FDA decision,
contract, guidance, upgrade with a clear reason), price above $10, average volume above 1M shares, above their
20- and 50-day averages. Past news alone doesn't count. Fewer than 3 is fine; none is fine.
JSON: {{"risk": "risk-on"|"mixed"|"risk-off", "spy": str, "qqq": str, "vix": str,
 "events_today": [str], "notes": [str], "ideas": [{{"ticker": str, "why": "one line"}}]}}"""
    b = runner(prompt, MARKET_READ + [AV + "NEWS_SENTIMENT", "WebSearch"], cfg.get("agents", {}).get("model", "sonnet"),
               cfg.get("agents", {}).get("timeout_seconds", 240), "WebSearch")
    ideas = [i for i in b.get("ideas", []) if isinstance(i, dict) and re.fullmatch(r"[A-Z.]{1,6}", str(i.get("ticker", "")))][:3]
    title = f"Market brief: {b.get('risk', '?')}"
    gap = calendar_gap(cfg, now.date())
    body = "\n".join([f"SPY {b.get('spy', '?')}", f"QQQ {b.get('qqq', '?')}", f"VIX {b.get('vix', '?')}"]
                     + (["", "Today:"] + [f"- {e}" for e in b.get("events_today", [])] if b.get("events_today") else [])
                     + ([""] + [f"- {x}" for x in b.get("notes", [])] if b.get("notes") else [])
                     + (["", gap] if gap else [])
                     + (["", "Ideas (agents review them at 8:40):"] + [f"- {i['ticker']}: {i.get('why', '')}" for i in ideas]
                        if ideas else []))
    return title, body, ideas


def pick_ideas(brief_ideas, morning_names, exclude, limit=3):
    """Brief ideas first, then the scanner's lane 2 candidates; no duplicates, nothing held or skipped."""
    out, why = [], {}
    for i in brief_ideas:
        t = i["ticker"].upper()
        if t not in exclude and t not in why:
            why[t] = i.get("why", "")
            out.append(t)
    for t in morning_names:
        if t not in exclude and t not in why:
            why[t] = "scanner lane 2 candidate (technicals pass)"
            out.append(t)
    return [(t, why[t]) for t in out[:limit]]


def performance_review(cfg, recap_body, now, runner=run_claude):
    prompt = f"""End-of-day review for the desk ({now:%Y-%m-%d}). Here is today's recap:
{recap_body}

Point out what went right, what to watch tomorrow, and any rule that was close to being broken. Be brief and concrete.
JSON: {{"headline": "under 60 characters", "points": [str, str, str]}}"""
    r = runner(prompt, [], cfg.get("agents", {}).get("news_model", "haiku"),
               cfg.get("agents", {}).get("timeout_seconds", 240))
    return "Review: " + r.get("headline", "today"), "\n".join(f"- {p}" for p in r.get("points", []))


def enabled(cfg):
    return cfg.get("agents", {}).get("enabled", False) and os.path.exists(claude_path())


def main():
    import scanner
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--review", nargs=2, metavar=("TICKER", "LANE"))
    ap.add_argument("--grade", nargs=2, metavar=("TICKER", "LANE"), help="fetch Robinhood data and grade it, no review")
    ap.add_argument("--brief", action="store_true")
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = scanner.load_cfg()
    now = dt.datetime.now(scanner.CT)
    import alerts
    if args.grade:
        import live_grades
        return print(json.dumps(live_grades.grade(cfg, args.grade[0].upper(), args.grade[1].lower(), now), indent=1, default=str))
    if args.review:
        v = review(cfg, args.review[0].upper(), args.review[1].lower(), "manual review", now)
        title, body = format_verdict(v, cfg)
    elif args.brief:
        title, body = market_brief(cfg, now)
    else:
        return ap.print_help()
    print(title + "\n" + body)
    if args.push:
        alerts.push(cfg, title, body, priority="default")


if __name__ == "__main__":
    main()
