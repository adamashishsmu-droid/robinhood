"""How the desk is working: where setups drop out, and how long reviews take. Reads the logs, sends nothing.

  python3 desk_stats.py        today
  python3 desk_stats.py 20     the last 20 calendar days

It ends with how your real fills compare with their tickets (what the Jan 7 review looks at) and what the final model
changed. A small sample of the setups Yahoo's data ruled out is kept in logs/rejects.jsonl; [agents] reject_samples in config.toml
says how many a day are also graded on Robinhood data, which costs Claude usage (0 = none). Signals, deliveries and review times are recorded from Dec 24, 2026.
"""
import argparse
import collections
import datetime as dt
import re
import statistics

import agents
import positions as pos
import signals


def kind_of(why):
    """One short label for a logged reason, without its numbers."""
    for start, label in (("scanner ", "under the review bar"), ("held for pacing", "waiting for a review slot"),
                         ("repeat", "reviewed recently"), ("you already hold", "already held"),
                         ("daily agent limit", "daily limit reached"), ("unproven", "pullback, info only")):
        if why.startswith(start):
            return label
    return re.sub(r"\s*[\d.,:$]+", "", why)[:50]


def seconds(rows, end):
    """Seconds from the start of each review to `end`, for the rows that have both."""
    return sorted((dt.datetime.fromisoformat(v[end]) - dt.datetime.fromisoformat(v["time"])).total_seconds()
                  for v in rows if v.get(end) and v.get("time"))


def spread_of(secs):
    if not secs:
        return "not measured yet"
    p95 = secs[min(len(secs) - 1, int(0.95 * len(secs)))]
    return f"typical {statistics.median(secs):.0f}s, slowest 5% over {p95:.0f}s ({len(secs)} reviews)"


def by(reviews, key):
    out = {}
    for v in reviews:
        out.setdefault(key(v), collections.Counter())["GO" if v.get("verdict") == "GO" else "NO"] += 1
    return out


def by_version(rows):
    """{review code: Counter of GO and NO}. Before Dec 28, 2026 only the commit was saved."""
    out = {}
    for v in rows:
        k = v.get("review_version") or (f"commit {v['commit']}" if v.get("commit") else "older code")
        out.setdefault(k, collections.Counter())[v.get("verdict")] += 1
    return out


def model_report(reviews):
    """What the final model changed, compared with Python's checks alone on the same evidence. Reviews from before both
    were saved are left out."""
    rows = [v for v in reviews if v.get("python_says") and v.get("model_says")]
    if not rows:
        return "The final model's own effect: not recorded yet"
    vetoes = [v for v in rows if v["python_says"] == "GO" and v["model_says"] != "GO"]
    out = [f"The final model, over {len(rows)} reviews: it agreed with Python on {sum(v['python_says'] == v['model_says'] for v in rows)}, and "
           f"stopped {len(vetoes)} that Python passed. Check each of these: was the reason real?"]
    return "\n".join(out + [f"  {str(v['time'])[5:16].replace('T', ' ')} {v['ticker']} {v['lane']}: {v.get('rule_broken') or 'no rule named'}. {v.get('reason', '')[:140]}"
                            for v in vetoes])


def execution(reviews, sent, opened, closed):
    """How the real fills compare with their tickets. sent: {review id: when ntfy took it}. What nobody recorded stays unknown."""
    tickets = {v["review_id"]: v for v in reviews if v.get("review_id") in sent}
    bought = {t.get("review"): t for t in opened if t.get("review") in tickets}
    own = [t for t in opened if t.get("signal", "own") == "own"]
    out = [f"Tickets sent: {len(tickets)}, bought: {len(bought)}, never bought: {len(tickets) - len(bought)}, your own ideas: {len(own)}"]
    slips = []
    for rid, t in bought.items():
        v, k = tickets[rid], tickets[rid]["ticket"]
        q = (v.get("verifier") or {}).get("quote") or {}
        at = dt.datetime.fromisoformat(sent[rid])
        parts = [f"{t['shares']} of {k['shares']} shares"]
        if t.get("plan_ask"):
            slips.append((t["entry"] - t["plan_ask"]) * 100)
            parts.append(f"{slips[-1]:+.1f}c vs the ask")
        parts.append(f"{(t['entry'] - k['entry']) * 100:+.1f}c vs the limit")
        if t.get("time"):
            filled = dt.datetime.fromisoformat(f"{t['date']}T{t['time']}").replace(tzinfo=at.tzinfo)
            parts.append(f"recorded {(filled - at).total_seconds():.0f}s after the ticket")
        if q.get("bid") and q.get("ask"):
            parts.append(f"spread {(q['ask'] - q['bid']) * 100:.1f}c")
        if q.get("time"):
            parts.append(f"quote {(at - dt.datetime.fromisoformat(str(q['time']).replace('Z', '+00:00'))).total_seconds():.0f}s old when sent")
        end = next((c for c in closed if c.get("id") and c["id"] == t.get("id")), None)
        parts.append(f"sold {end['exit']:.2f}, {end['pnl']:+.2f}" if end else "still open")
        out.append(f"  {t['date']} {t['ticker']}: " + ", ".join(parts))
    out.append(f"Entry slippage: typical {statistics.median(slips):+.1f}c over {len(slips)} fills" if slips else "Entry slippage: unknown, no ticket was bought yet")
    return "\n".join(out + ["Real exit costs: unknown, since the ask and bid at the exit aren't recorded"])


def report(since, logs=None, trades=(), closed=()):
    logs = logs or agents.LOGS
    day = lambda r, k="time": str(r.get(k, ""))[:10] >= since.isoformat()
    flagged = [r for r in signals._rows(logs / "signals.jsonl") if day(r)]
    skipped = [r for r in signals._rows(logs / "agent_events.jsonl") if day(r)]
    reviews = [r for r in signals._rows(logs / "verdicts.jsonl") if day(r)]
    sent = {r.get("review_id"): r.get("sent_at") for r in signals._rows(logs / "sent.jsonl")}
    rejects = [r for r in signals._rows(logs / "rejects.jsonl") if day(r)]
    checked = [r for r in signals._rows(logs / "reject_grades.jsonl") if day(r)]
    gos = [v for v in reviews if v.get("verdict") == "GO"]
    nos = collections.Counter(
        "no usable data" if (v.get("verifier") or {}).get("data_problem") else
        "a hard limit or the news" if v.get("problems") else
        "a MUST failed" if not (v.get("verifier") or {}).get("musts_pass") else "score or judgment"
        for v in reviews if v.get("verdict") != "GO")
    linked = [t for t in trades if day(t, "date") and t.get("signal", "own") != "own"]
    out = [f"Since {since}",
           f"Flagged by the scanner: {len(flagged)} ({len({(r.get('ticker'), str(r.get('time'))[:10]) for r in flagged})} different stock-days)"]
    out += [f"  not reviewed, {k}: {n}" for k, n in collections.Counter(kind_of(r.get("why", "")) for r in skipped).most_common()]
    out += [f"Reviewed: {len(reviews)} ({sum(v.get('source') == 'phone' for v in reviews)} from the phone)"]
    out += [f"  asked for by {k or 'older code'}: {n['GO']} GO, {n['NO']} NO" for k, n in by(reviews, lambda v: v.get("source")).items()]
    out += [f"  NO, {k}: {n}" for k, n in nos.most_common()]
    out += [f"  GO: {len(gos)}, delivered to the phone with a ticket: {sum(v.get('review_id') in sent for v in gos)}",
            *[f"  judged by {k}: {n['GO']} GO, {n['NO']} NO" for k, n in by_version(reviews).items()],
            f"Bought from a GO: {len(linked)}",
            f"Time to grade and check the news: {spread_of(seconds([v for v in reviews if v.get('graded_at')], 'graded_at'))}",
            f"Time to the final answer: {spread_of(seconds([v for v in reviews if v.get('graded_at')], 'sent_at'))}",
            f"Kept from the setups Yahoo ruled out: {len(rejects)} (about 1 in 50), graded on Robinhood data: {len(checked)}, "
            f"of which would have qualified for a review: {sum(bool(r.get('musts_pass')) for r in checked)}",
            "", model_report(reviews), "", execution([v for v in reviews if v.get("ticket")], sent, [t for t in trades if day(t, "date")], closed)]
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("days", nargs="?", type=int, default=1)
    args = ap.parse_args()
    today = dt.date.today()
    print(report(today - dt.timedelta(days=args.days - 1), trades=pos.opened_trades(), closed=pos.journal()))


if __name__ == "__main__":
    main()
