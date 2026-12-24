"""How the desk is working: where setups drop out, and how long reviews take. Reads the logs, sends nothing.

  python3 desk_stats.py        today
  python3 desk_stats.py 20     the last 20 calendar days

It can't see setups the first pass on Yahoo data never flagged. Finding those means grading a sample of
quiet bars on Robinhood data, which costs Claude usage. Signals, deliveries and review times are recorded from Dec 24, 2026.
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


def by_version(rows):
    """{review code: Counter of GO and NO}. Before Dec 28, 2026 only the commit was saved."""
    out = {}
    for v in rows:
        k = v.get("review_version") or (f"commit {v['commit']}" if v.get("commit") else "older code")
        out.setdefault(k, collections.Counter())[v.get("verdict")] += 1
    return out


def report(since, logs=None, trades=()):
    logs = logs or agents.LOGS
    day = lambda r, k="time": str(r.get(k, ""))[:10] >= since.isoformat()
    flagged = [r for r in signals._rows(logs / "signals.jsonl") if day(r)]
    skipped = [r for r in signals._rows(logs / "agent_events.jsonl") if day(r)]
    reviews = [r for r in signals._rows(logs / "verdicts.jsonl") if day(r)]
    sent = {r.get("review_id") for r in signals._rows(logs / "sent.jsonl")}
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
    out += [f"  NO, {k}: {n}" for k, n in nos.most_common()]
    out += [f"  GO: {len(gos)}, delivered to the phone with a ticket: {sum(v.get('review_id') in sent for v in gos)}",
            *[f"  judged by {k}: {n['GO']} GO, {n['NO']} NO" for k, n in by_version(reviews).items()],
            f"Bought from a GO: {len(linked)}",
            f"Time to grade and check the news: {spread_of(seconds([v for v in reviews if v.get('graded_at')], 'graded_at'))}",
            f"Time to the final answer: {spread_of(seconds([v for v in reviews if v.get('graded_at')], 'sent_at'))}"]
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("days", nargs="?", type=int, default=1)
    args = ap.parse_args()
    today = dt.date.today()
    print(report(today - dt.timedelta(days=args.days - 1), trades=pos.opened_trades()))


if __name__ == "__main__":
    main()
