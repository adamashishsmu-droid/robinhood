"""Open positions and price watches, kept in positions.toml next to this file. Every buy and sale is also a line in
logs/trades.jsonl, written first. Each trade has an id in both, so problems() can tell when they disagree.

Add or close with the command line instead of editing by hand:
  python3 scanner.py --add MUU earnings 60 16.52 12.56 21.48
  python3 scanner.py --close MUU 21.48          all of it, or a part: --close MUU 21.48 20
  python3 scanner.py --add-more MUU 16.40 20

A trade bought or sold in pieces stays one trade: "opened", then "bought_more" and "sold_part" for each piece, then one
"closed" line with the average prices and the whole P&L. Daily loss limits count each piece the day it's sold.
"""
import contextlib
import datetime as dt
import functools
import json
import logging
import math
import os
import secrets
import tomllib
from pathlib import Path

PATH = Path(__file__).parent / "positions.toml"
LANES = ("scalp", "catalyst", "earnings", "pullback", "hold")
log = logging.getLogger("scanner")


@contextlib.contextmanager
def _lock(path):
    """One writer at a time, across threads and programs (scanner, dashboard, Terminal)."""
    import fcntl
    p = Path(path).parent / "logs" / "positions.lock"
    p.parent.mkdir(exist_ok=True)
    with open(p, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _one_at_a_time(fn):
    """Hold the lock from reading the file to saving it, so no change is lost."""
    @functools.wraps(fn)
    def run(*a, path=PATH, **k):
        with _lock(path):
            return fn(*a, path=path, **k)
    return run


def _num(x, name, above=None):
    v = float(x)
    if not math.isfinite(v) or v < 0 or (above is not None and v <= above):
        raise ValueError(f"{name} must be a number" + (" above 0" if above == 0 else ", 0 or more"))
    return v


def load(path=PATH):
    if not path.exists():
        return {"position": [], "watch": [], "skip": [], "checked": []}
    with open(path, "rb") as f:
        data = tomllib.load(f)
    data.setdefault("position", [])
    data.setdefault("watch", [])
    data.setdefault("skip", [])
    data.setdefault("checked", [])
    return data


def _val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(str(v), ensure_ascii=False).replace("\x7f", "")      # TOML escapes text the same way


def save(data, path=PATH):
    path = Path(path).resolve()                    # a release folder only links to this file: write to the real one
    out = ["# Open positions and price watches. Use scanner.py --add / --close to change.", ""]
    if "trades_logged" in data:                    # how many journal lines there should be, so a lost one is noticed
        out += [f"trades_logged = {int(data['trades_logged'])}", ""]
    for kind in ("position", "watch", "skip", "checked"):
        for item in data.get(kind, []):
            out.append(f"[[{kind}]]")
            out += [f"{k} = {_val(v)}" for k, v in item.items()]
            out.append("")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")       # a crash leaves the old file whole
    try:
        tmp.write_text("\n".join(out))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _journal(path):
    return Path(path).parent / "logs" / "trades.jsonl"


def _rows(path):
    """(rows, numbers of the damaged lines) from the journal. Raises OSError if it's there but can't be read."""
    try:
        lines = _journal(path).read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return [], []
    rows, bad = [], []
    for i, ln in enumerate(lines, 1):
        try:
            row = json.loads(ln)
            if not (isinstance(row, dict) and row.get("action")) or ("pnl" in row and not math.isfinite(row["pnl"])):
                raise ValueError
            rows.append(row)
        except (ValueError, TypeError):
            bad.append(i)
    return rows, bad


def _seen(path):
    """The rows that can be read, for lists on screen. Limits use problems() to know if any are missing."""
    try:
        return _rows(path)[0]
    except OSError:
        return []


def _append(path, row):
    """Add one line and wait until it's on the disk."""
    f = _journal(path)
    f.parent.mkdir(exist_ok=True)
    with open(f, "ab+") as fh:
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":                # a line cut off by a crash stays on its own
                fh.write(b"\n")
        fh.write(json.dumps(row).encode() + b"\n")
        fh.flush()
        os.fsync(fh.fileno())


def _log_trade(path, data, action, p, **extra):
    """Append to the journal and count the line in the book. Raises OSError if it can't be written."""
    if "trades_logged" not in data:
        try:
            rows, bad = _rows(path)
            data["trades_logged"] = len(rows) + len(bad)
        except OSError:
            pass
    if action in ("opened", "bought_more", "sold_part", "closed"):
        extra.setdefault("fill", secrets.token_hex(4))
    _append(path, {"date": dt.date.today().isoformat(), "time": f"{dt.datetime.now():%H:%M:%S}", "action": action, **p, **extra})
    data["trades_logged"] = data.get("trades_logged", 0) + 1


def _is(row, p):
    """True if this journal row is about this position. Trades from before ids are matched by their numbers."""
    if p.get("id") or row.get("id"):
        return row.get("id") == p.get("id")
    first = lambda r: (r.get("ticker"), r.get("first_entry", r.get("entry")), r.get("first_shares", r.get("shares")), r.get("opened"))
    return first(row) == first(p)


def _count(rows, p):
    """(shares this position has by the journal, the last buy or sale of a part), or (None, None) if it isn't there."""
    n = last = None
    for r in rows:
        if not _is(r, p):
            continue
        step = {"bought_more": r.get("added", 0), "sold_part": -r.get("sold", 0)}.get(r["action"])
        if r["action"] in ("opened", "adjusted"):
            n, last = r["shares"], None
        elif r["action"] == "closed":
            n = last = None
        elif step is not None and n is not None:
            n, last = n + step, r
    return n, last


def _unfinished(rows, p):
    """The buy or sale of a part that's in the journal but not in the book, because the Mac stopped in between. Or None."""
    n, last = _count(rows, p)
    if last is None or n == p["shares"]:
        return None
    before = n - last["added"] if last["action"] == "bought_more" else n + last["sold"]
    return last if before == p["shares"] else None


def _again(r):
    more = r["action"] == "bought_more"
    return (f"the {'buy' if more else 'sale'} of {r['added' if more else 'sold']} {r['ticker']} is in the journal but not in the book. Record it again: "
            f"python3 scanner.py {'--add-more' if more else '--close'} {r['ticker']} {r['price' if more else 'exit']!r} {r['added' if more else 'sold']}")


def _unsold(rows):
    """The buys in the journal with no sale or removal after them, oldest first."""
    out = []
    for r in rows:
        if r["action"] == "opened":
            out.append(r)
        elif r["action"] == "closed":
            same = [x for x in out if _is(x, r)]
            if same:
                out.remove(same[-1])
    return out


def problems(path=PATH):
    """Everything wrong with the trade records. While there is anything, losses and open risk can't be trusted, so
    there are no new tickets. Buys and sales can still be recorded."""
    try:
        data = load(path)
        held = [(p["ticker"], p) for p in data["position"]]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [f"positions.toml can't be read ({type(e).__name__})"]
    try:
        rows, bad = _rows(path)
    except OSError as e:
        return [f"the trade journal can't be read ({type(e).__name__})"]
    out = [f"line {', '.join(map(str, bad[:5]))} of the trade journal is damaged"] if bad else []
    lost = data.get("trades_logged", 0) - len(rows) - len(bad)
    if lost > 0:
        out.append(f"{lost} line{'s are' if lost > 1 else ' is'} missing from the trade journal")
    ids = lambda action: {r["id"]: r["ticker"] for r in rows if r["action"] == action and r.get("id")}
    opened, closed, book = ids("opened"), ids("closed"), {p["id"]: t for t, p in held if p.get("id")}
    out += [f"{t} is held, but its buy isn't in the journal" for i, t in book.items() if i not in opened]
    out += [f"{t} was sold in the journal, but is still held: record the sale again" for i, t in book.items() if i in closed]
    out += [f"{t} was bought in the journal, but isn't held: record the buy again" for i, t in opened.items()
            if i not in closed and i not in book]
    for t, p in held:
        n, last = _count(rows, p)
        if n is not None and n != p["shares"]:
            stuck = _unfinished(rows, p)
            out.append(_again(stuck) if stuck else f"{t}: the book says {p['shares']} shares, the journal {n}")
    return out


@_one_at_a_time
def accept(why, path=PATH):
    """Make the journal and the book agree again, after you compared both with Fidelity. The book is taken as right, except
    for a sale that's already in the journal. A damaged journal is kept as a copy first. A trade that was bought and is
    neither held nor sold is refused: its sale may be the damaged line, and dropping it would erase a loss."""
    if len(str(why).split()) < 2:
        raise ValueError("say what you checked, in a few words")
    data = load(path)
    rows, bad = _rows(path)
    ids = lambda action: {r["id"] for r in rows if r["action"] == action and r.get("id")}
    opened, closed = ids("opened"), ids("closed")
    lost = [r for r in _unsold(rows) if not any(_is(r, p) for p in data["position"])]
    if lost:
        r = lost[0]
        raise ValueError(f"{r['ticker']} was bought on {r['opened']} and is neither held nor sold in the records. Put it back with: python3 scanner.py "
                         f"--add {r['ticker']} {r['lane']} {r['shares']} {r['entry']} {r['stop']} {r['target']}   Then record the sale with "
                         f"--close {r['ticker']} PRICE, or take it out with --remove {r['ticker']} WHY if you never bought it")
    stuck = next(filter(None, (_unfinished(rows, p) for p in data["position"])), None)
    if stuck:
        raise ValueError(_again(stuck))
    f = _journal(path)
    if bad:
        f.with_name(f"trades-damaged-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl").write_bytes(f.read_bytes())
        tmp = f.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.replace(tmp, f)
    data["trades_logged"] = len(rows)
    data["position"] = [p for p in data["position"] if p.get("id") not in closed]
    for p in data["position"]:
        if p.get("id") and p["id"] not in opened:
            _log_trade(path, data, "opened", p, late=why)
        n = _count(rows, p)[0]
        if n is None or n == p["shares"]:
            continue
        if "bought" in p and p["bought"] - p["gone"] == p["shares"]:       # the book adds up, so a piece is missing from the journal
            mine = [r for r in rows if _is(r, p)]
            total = lambda action, count, price: sum(r[count] * r[price] for r in mine if r["action"] == action)
            if n > p["shares"]:
                sold = n - p["shares"]
                _log_trade(path, data, "sold_part", p, late=why, sold=sold, exit=round((p["got"] - total("sold_part", "sold", "exit")) / sold, 6),
                           pnl=round(p["taken"] - sum(r["pnl"] for r in mine if r["action"] == "sold_part"), 2))
            else:
                more_ = p["shares"] - n
                first = p["first_entry"] * p["first_shares"]
                _log_trade(path, data, "bought_more", p, late=why, added=more_,
                           price=round((p["paid"] - first - total("bought_more", "added", "price")) / more_, 6))
            continue
        if "bought" in p:                                                  # the count was changed by hand
            p.update(bought=p["bought"] + p["shares"] - n, paid=p["paid"] + (p["shares"] - n) * p["entry"])
        _log_trade(path, data, "adjusted", p, why=why)
    _log_trade(path, data, "checked", {"why": why})
    save(data, path)


def trades_on(day, path=PATH):
    """[(action, position dict)] logged on `day` (adds, stops and closes)."""
    return [(t.pop("action"), t) for t in _seen(path) if t.get("date") == day.isoformat() and t["action"] != "checked"]


def _ledger(path, text):
    import ledger
    ledger.append(f"{dt.datetime.now():%H:%M} {text}", path=Path(path).parent / "LEDGER.md")


@_one_at_a_time
def add(ticker, lane, shares, entry, stop, target, opened=None, path=PATH, plan="recent", ref=None):
    """Record a buy. plan is the GO it came from, None for your own idea, or "recent" to look for one."""
    if lane not in LANES:
        raise ValueError(f"lane must be one of {', '.join(LANES)}")
    ticker, n = ticker.upper(), int(shares)
    if n <= 0:
        raise ValueError("shares must be above 0")
    entry, stop, target = _num(entry, "entry", above=0), _num(stop, "stop"), _num(target, "target")
    given, opened = opened, dt.date.fromisoformat(opened).isoformat() if opened else dt.date.today().isoformat()
    data = load(path)
    if any(p["ticker"] == ticker for p in data["position"]):
        raise ValueError(f"{ticker} is already open; --close it first")
    data["position"].append(dict(
        ticker=ticker, lane=lane, shares=n, entry=entry, stop=stop, target=target, opened=opened))
    if isinstance(plan, dict) or data["position"][-1]["opened"] == dt.date.today().isoformat():      # link it to its GO
        import signals
        if plan == "recent":
            plan = signals.recent_go(ticker, dt.datetime.now().astimezone(), Path(path).parent / "logs" / "verdicts.jsonl", lane)
        data["position"][-1].update(signals.plan_fields(plan))
    p = data["position"][-1]
    mine = lambda r: all(r.get(k) == p[k] for k in ("ticker", "lane", "shares", "entry") + (("opened",) if given else ()))
    rows = _seen(path)
    before = next((r for r in _unsold(rows) if mine(r)), None)
    if before:                                      # a crash came between the journal and the book: finish that buy
        now = {k: p[k] for k in ("stop", "target")}
        p.clear()                                   # its first date and the GO it came from stay
        p.update({k: v for k, v in before.items() if k not in ("action", "date", "time", "late", "fill", "ref")}, **now)
        data["trades_logged"] = max(data.get("trades_logged", 0), len(rows))
    else:
        p["id"] = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{ticker}-{secrets.token_hex(3)}"
        try:
            _log_trade(path, data, "opened", p, **({"ref": ref} if ref else {}))
        except OSError:                             # what you hold matters more: keep it, and problems() says so
            log.error("couldn't write the %s buy to the trade journal", ticker)
    save(data, path)
    if isinstance(plan, dict) and plan.get("review_id"):
        import desk_store
        try:                                        # from here the position holds the risk, not the ticket
            desk_store.settle(Path(path).parent / "logs", plan["review_id"], "consumed")
        except (OSError, ValueError) as e:
            log.error("couldn't mark the %s ticket as bought: %s", ticker, e)
    stops = (f"OCO stop {p['stop']:.2f} / target {p['target']:.2f}" if p["stop"] or p["target"] else "no stop/target")
    _ledger(path, f"Bought {p['shares']} {ticker} @ {p['entry']:.2f} ({lane}), {stops}. "
                  f"Cost ${p['shares'] * p['entry']:,.2f}.")
    return data


def r_multiple(p, exit_price):
    """(R, basis). Uses the stop you set, or the GO ticket's planned stop when none was logged."""
    for stop, basis in ((p.get("orig_stop") or p["stop"], "stop"), (p.get("plan_stop", 0), "plan")):
        if 0 < stop < p["entry"]:
            return round((exit_price - p["entry"]) / (p["entry"] - stop), 2), basis
    return None, None


PIECES = ("bought", "gone", "paid", "got", "taken", "parts")        # running totals of a trade done in pieces


def _in_pieces(p):
    """Start the running totals: shares bought and sold, what they cost and brought in, and the P&L taken so far."""
    if "bought" not in p:
        p.update(first_entry=p["entry"], first_shares=p["shares"], bought=p["shares"], gone=0, paid=round(p["entry"] * p["shares"], 6),
                 got=0.0, taken=0.0, parts=0)
    return p


def _closed(p, exit_price):
    """(journal record, ledger line) for a position being closed. One done in pieces is recorded whole, at its average
    prices; pnl_last is what this last piece added."""
    rec = {k: v for k, v in p.items() if k not in PIECES}
    last = p["shares"], exit_price
    rec["exit"] = exit_price
    rec["pnl"] = round((exit_price - p["entry"]) * p["shares"], 2)
    if "bought" in p:
        got = p["got"] + exit_price * p["shares"]
        rec.update(shares=p["bought"], entry=round(p["paid"] / p["bought"], 6), exit=round(got / p["bought"], 6), pnl=round(got - p["paid"], 2))
        rec.update(pnl_last=round(rec["pnl"] - p["taken"], 2), shares_last=last[0], exit_last=exit_price)
    p, exit_price = rec, rec["exit"]
    rec["r"], basis = r_multiple(p, exit_price)
    if basis:
        rec["r_basis"] = basis
    if p.get("plan_ask"):
        rec["slip_cents"] = round((p.get("first_entry", p["entry"]) - p["plan_ask"]) * 100, 1)
    if p["lane"] == "scalp":
        rec["overnight"] = p["opened"] != dt.date.today().isoformat()
    r_txt = f", {rec['r']:+.2f}R" + (" vs the planned stop" if basis == "plan" else "") if rec["r"] is not None else ""
    return rec, (f"Sold {p['shares']} {p['ticker']} @ {exit_price:.2f} ({p['lane']}): P&L "
                 f"{'-' if rec['pnl'] < 0 else '+'}${abs(rec['pnl']):,.2f}{r_txt} "
                 f"[({exit_price:.2f} - {p['entry']:.2f}) x {p['shares']}].")


def _find(ticker, data):
    gone = [p for p in data["position"] if p["ticker"] == ticker.upper()]
    if not gone:
        raise ValueError(f"{ticker.upper()} isn't in positions.toml")
    return gone


def _finish(path, data, gone, record):
    """Journal the end of each position, then take it out of the book. If the journal can't be written the position
    stays and nothing is lost. A sale the journal already has (a crash before the book was saved) isn't added again."""
    rows = _rows(path)[0]
    for p in gone:
        if p.get("id") and not any(r["action"] == "opened" and _is(r, p) for r in rows):
            _log_trade(path, data, "opened", p, date=p["opened"], late="the buy was missing")
        last = next((r for r in reversed(rows) if r["action"] in ("opened", "closed") and r.get("ticker") == p["ticker"]), None) \
            if not p.get("id") else next((r for r in rows if r["action"] == "closed" and _is(r, p)), None)
        if last and last["action"] == "closed" and _is(last, p):
            data["trades_logged"] = max(data.get("trades_logged", 0), len(rows))
        else:
            _log_trade(path, data, "closed", record(p))
    data["position"] = [p for p in data["position"] if p not in gone]
    save(data, path)


@_one_at_a_time
def close(ticker, exit_price, path=PATH, sure=False, shares=None, ref=None):
    """Record a sale at the price you got: P&L and R go to the journal. shares: how many, when it isn't all of them.
    ref: the phone message it came from, so the same one can't sell twice. A wrong entry is taken out with remove()."""
    if not str(exit_price or "").strip():
        raise ValueError(f"nothing saved: give the price you sold {ticker.upper()} at. To take out a wrong entry instead, run: "
                         f"python3 scanner.py --remove {ticker.upper()} WHY")
    x = _num(exit_price, "exit price", above=0)
    data = load(path)
    gone = _find(ticker, data)
    for p in gone:                      # a slipped decimal would put a huge false loss in the journal and the trial
        _likely(p, x, sure, f"--close {p['ticker']} {x!r}" + (f" {shares}" if shares is not None else ""))
    rows = _seen(path)
    held, stuck = gone[0]["shares"], _unfinished(rows, gone[0])
    n = held if shares is None else _whole(shares)
    if n > held:
        raise ValueError(f"nothing saved: you hold {held} {gone[0]['ticker']}, not {n}")
    again = stuck and stuck["action"] == "sold_part" and (stuck["sold"], stuck["exit"]) == (n, x)
    if stuck and not again:
        raise ValueError("nothing saved: " + _again(stuck))
    if not again and _done(rows, ref) and not any(r["action"] == "closed" and _is(r, gone[0]) for r in rows):
        return data
    if n < held:
        return _part(path, data, gone[0], "sold_part", n, x, None if again else ref or "", rows)
    _finish(path, data, gone, lambda p: dict(_closed(p, x)[0], **({"ref": ref} if ref else {})))
    for p in gone:
        _ledger(path, _closed(p, x)[1])
    return data


def _whole(shares):
    n = float(shares)
    if n != int(n) or n < 1:
        raise ValueError("shares must be a whole number above 0")
    return int(n)


def _done(rows, ref):
    return bool(ref) and any(r.get("ref") == ref for r in rows)


def recorded(ref, path=PATH):
    """"whole" if the trade from this message is in the journal and the book, "half" if the Mac stopped between the two, else ""."""
    rows = _seen(path)
    r = next((r for r in rows if ref and r.get("ref") == ref), None)
    if not r:
        return ""
    held = next((p for p in load(path)["position"] if _is(r, p)), None)
    if r["action"] == "opened":
        return "whole" if held or any(x["action"] == "closed" and _is(x, r) for x in rows) else "half"
    if r["action"] == "closed":
        return "half" if held else "whole"
    return "half" if held and _unfinished(rows, held) is r else "whole"


def _likely(p, x, sure, command):
    off = abs(x / p["entry"] - 1) if p["entry"] else 0
    if off > (0.25 if p["lane"] == "scalp" else 0.6) and not sure:
        raise ValueError(f"nothing saved: {x:g} is {off:.0%} away from your {p['entry']:g} entry. If it's right, run: "
                         f"python3 scanner.py {command} sure")


def _part(path, data, p, action, n, x, ref, rows):
    """Record one piece: journal first, then the book. ref None means the journal has it already, from before a crash."""
    _in_pieces(p)
    if action == "sold_part":
        pnl = round((x - p["entry"]) * n, 2)
        p.update(shares=p["shares"] - n, gone=p["gone"] + n, got=round(p["got"] + x * n, 6), taken=round(p["taken"] + pnl, 2), parts=p["parts"] + 1)
        extra = dict(sold=n, exit=x, pnl=pnl)
        said = f"Sold {n} of {p['shares'] + n} {p['ticker']} @ {x:.2f} ({p['lane']}): P&L {'-' if pnl < 0 else '+'}${abs(pnl):,.2f}, {p['shares']} left."
    else:
        p.update(entry=round((p["entry"] * p["shares"] + x * n) / (p["shares"] + n), 6), shares=p["shares"] + n,
                 bought=p["bought"] + n, paid=round(p["paid"] + x * n, 6))
        extra = dict(added=n, price=x)
        said = f"Bought {n} more {p['ticker']} @ {x:.2f} ({p['lane']}): {p['shares']} held, average {p['entry']:.2f}."
    if ref is None:
        data["trades_logged"] = max(data.get("trades_logged", 0), len(rows))
    else:
        _log_trade(path, data, action, p, **extra, **({"ref": ref} if ref else {}))
    save(data, path)
    _ledger(path, said)
    return data


@_one_at_a_time
def more(ticker, price, shares, path=PATH, sure=False, ref=None):
    """Record more shares of something you hold. The entry becomes the average, and the first stop stays the one for R."""
    x, n, data = _num(price, "price", above=0), _whole(shares), load(path)
    p, rows = _find(ticker, data)[0], _seen(path)
    _likely(p, x, sure, f"--add-more {p['ticker']} {x!r} {n}")
    stuck = _unfinished(rows, p)
    again = stuck and stuck["action"] == "bought_more" and (stuck["added"], stuck["price"]) == (n, x)
    if stuck and not again:
        raise ValueError("nothing saved: " + _again(stuck))
    if not again and _done(rows, ref):
        return data
    return _part(path, data, p, "bought_more", n, x, None if again else ref or "", rows)


@_one_at_a_time
def remove(ticker, reason, path=PATH):
    """Take out an entry that was wrong, with the reason. It isn't a sale, so it has no P&L."""
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ValueError("say why, for example: typed the wrong ticker")
    data = load(path)
    gone = _find(ticker, data)
    if any(p.get("parts") for p in gone):
        raise ValueError(f"part of {ticker.upper()} is already recorded as sold, so it can't be taken out as a wrong entry")
    _finish(path, data, gone, lambda p: dict(p, removed_because=reason))
    for p in gone:
        _ledger(path, f"Removed {p['ticker']} ({p['lane']}) from tracking, not a sale: {reason}.")
    return data


@_one_at_a_time
def move_stop(ticker, new_stop, path=PATH):
    """Change a stop (for example to breakeven at +1R). Keeps the original stop for R math."""
    new_stop = _num(new_stop, "stop")
    data = load(path)
    for p in data["position"]:
        if p["ticker"] == ticker.upper():
            if p["stop"]:                  # a first stop on a trade that had none is the original
                p.setdefault("orig_stop", p["stop"])
            old, p["stop"] = p["stop"], new_stop
            try:
                _log_trade(path, data, "stop", dict(p, old_stop=old))
            except OSError:
                log.error("couldn't write the %s stop to the trade journal", p["ticker"])
            save(data, path)
            _ledger(path, f"Moved {p['ticker']} stop {old:.2f} -> {p['stop']:.2f} (OCO replaced on Fidelity).")
            return data
    raise ValueError(f"{ticker.upper()} isn't in positions.toml")


def journal(path=PATH):
    """Closed trades that have an exit price, oldest first."""
    return [t for t in _seen(path) if t["action"] == "closed" and "exit" in t]


def opened_trades(path=PATH):
    """Every fill logged so far, oldest first (still open or not), without the entries that were taken out as wrong."""
    out = []
    for t in _seen(path):
        if t["action"] == "opened":
            out.append(t)
        elif t["action"] == "closed" and not t.get("exit"):
            same = [x for x in out if _is(x, t)]
            if same:
                out.remove(same[-1])
    return out


def results(trades):
    """{lane or 'all': stats} from journal() rows."""
    groups = {"all": trades}
    for t in trades:
        groups.setdefault(t["lane"], []).append(t)
    out = {}
    for k, ts in groups.items():
        wins = [t["pnl"] for t in ts if t["pnl"] > 0]
        losses = [t["pnl"] for t in ts if t["pnl"] <= 0]
        rs = [t["r"] for t in ts if t.get("r") is not None]
        out[k] = {"n": len(ts), "wins": len(wins), "win_rate": round(len(wins) / len(ts) * 100) if ts else 0,
                  "pnl": round(sum(t["pnl"] for t in ts), 2),
                  "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
                  "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
                  "avg_r": round(sum(rs) / len(rs), 2) if rs else None}
    return out


def _taken_on(lane, day, path):
    """The day's P&L, piece by piece, in order."""
    return [t["pnl"] if t["action"] == "sold_part" else t.get("pnl_last", t["pnl"]) for t in _seen(path)
            if (t["action"] == "sold_part" or (t["action"] == "closed" and "exit" in t)) and t["lane"] == lane and t["date"] == day.isoformat()]


def realized_today(lane, day, path=PATH):
    return round(sum(_taken_on(lane, day, path)), 2)


def realized_low(lane, day, path=PATH):
    """The lowest the day's realized P&L has been, 0 or less. A limit that was reached stays reached after a winner."""
    total = low = 0.0
    for pnl in _taken_on(lane, day, path):
        total = round(total + pnl, 2)
        low = min(low, total)
    return low


def export(path=PATH):
    """Write logs/trades.csv, one line per trade, from the journal. It can be thrown away and made again."""
    import csv
    keep = ("id", "ticker", "lane", "signal", "opened", "date", "shares", "entry", "exit", "pnl", "r")
    rows, f = _rows(path)[0], _journal(path).with_name("trades.csv")
    done = [r for r in rows if r["action"] == "closed" and "exit" in r]
    tmp = f.with_suffix(".tmp")
    with open(tmp, "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow([k if k != "date" else "closed" for k in keep])
        out.writerows([r.get(k, "") for k in keep] for r in done)
        out.writerows([p.get(k, "") if k != "date" else "" for k in keep] for p in load(path)["position"])
    os.replace(tmp, f)
    return f


def swing_risk(data):
    """Open dollar risk across lanes 2 + 4 (zero once the stop is at or above entry)."""
    return sum(max(0.0, (p["entry"] - p["stop"]) * p["shares"])
               for p in data["position"] if p["lane"] in ("catalyst", "pullback"))


def held_tickers(data):
    return {p["ticker"] for p in data["position"]}


@_one_at_a_time
def add_watch(ticker, direction, level, note="", path=PATH):
    if direction not in ("above", "below"):
        raise ValueError("direction must be above or below")
    data = load(path)
    data["watch"].append({"ticker": ticker.upper(), direction: _num(level, "level", above=0), "note": note})
    save(data, path)
    return data


@_one_at_a_time
def remove_watch(ticker, path=PATH):
    data = load(path)
    data["watch"] = [w for w in data["watch"] if w["ticker"] != ticker.upper()]
    save(data, path)
    return data


@_one_at_a_time
def add_skip(ticker, days=7, today=None, path=PATH):
    """Hide a ticker from the swing scans and scalp alerts for `days` calendar days (you passed on it)."""
    today = today or dt.date.today()
    data = load(path)
    data["skip"] = [k for k in data["skip"] if k["ticker"] != ticker.upper()]
    until = today + dt.timedelta(days=int(days))
    data["skip"].append({"ticker": ticker.upper(), "until": until.isoformat()})
    save(data, path)
    return until


@_one_at_a_time
def remove_skip(ticker, path=PATH):
    data = load(path)
    data["skip"] = [k for k in data["skip"] if k["ticker"] != ticker.upper()]
    save(data, path)


def skipped(data, today=None):
    today = today or dt.date.today()
    return {k["ticker"] for k in data.get("skip", []) if dt.date.fromisoformat(k["until"]) >= today}


@_one_at_a_time
def add_checked(tickers, days=0, today=None, path=PATH):
    """Names Claude already reviewed from the morning lists: leave them out of that push
    through today plus `days` more calendar days. They still count for the pullback scans."""
    today = today or dt.date.today()
    names = {t.upper() for t in tickers}
    data = load(path)
    data["checked"] = [k for k in data["checked"] if k["ticker"] not in names]
    until = (today + dt.timedelta(days=int(days))).isoformat()
    data["checked"] += [{"ticker": t, "until": until} for t in sorted(names)]
    save(data, path)
    return dt.date.fromisoformat(until)


@_one_at_a_time
def remove_checked(path=PATH):
    data = load(path)
    data["checked"] = []
    save(data, path)


def checked(data, today=None):
    today = today or dt.date.today()
    return {k["ticker"] for k in data.get("checked", []) if dt.date.fromisoformat(k["until"]) >= today}
