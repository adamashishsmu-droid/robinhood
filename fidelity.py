"""Compares your trade records with a Fidelity history file. It only reads: nothing is changed, here or at Fidelity.

    python3 fidelity.py ~/Downloads/History_for_Account.csv

On fidelity.com: Activity & Orders, History, then Download. The file stays on this Mac.
"""
import argparse
import collections
import csv
import datetime as dt
import re
from pathlib import Path

import positions as pos

CLOSE = 0.0051          # prices this near are the same: Fidelity shows averages, the desk often two decimals


def read(path):
    """[(day, ticker, "buy" or "sell", shares, price)] for the stock trades in the file."""
    lines = Path(path).expanduser().read_text(encoding="utf-8-sig", errors="replace").splitlines()
    top = next((i for i, ln in enumerate(lines) if "Action" in ln and "Symbol" in ln and "Quantity" in ln and "Date" in ln), None)
    if top is None:
        raise ValueError("this isn't a Fidelity history file: no line with Date, Action, Symbol and Quantity")
    rows = csv.DictReader(lines[top:])
    col = lambda word: next((c for c in rows.fieldnames if c and word in c), None)
    day, price, out = col("Date"), col("Price"), []
    number = lambda x: abs(float(str(x).replace("$", "").replace(",", "")))
    for r in rows:
        side = re.match(r"\s*YOU (BOUGHT|SOLD)\b", r.get("Action") or "")
        ticker = (r.get("Symbol") or "").strip()
        if not side or not re.fullmatch(r"[A-Z.]{1,6}", ticker):
            continue                                        # dividends, transfers, options and the notes at the end
        out.append((dt.datetime.strptime(r[day].strip(), "%m/%d/%Y").date().isoformat(), ticker,
                    "buy" if side.group(1) == "BOUGHT" else "sell", number(r["Quantity"]), number(r[price])))
    return out


def desk(rows):
    """[(day, ticker, side, shares, price, trade)] from the journal, without the entries taken out as wrong."""
    out = []
    for r in rows:
        who = r.get("id") or (r.get("ticker"), r.get("opened"), r.get("first_entry", r.get("entry")))
        if r["action"] == "opened":
            out.append((r["opened"], r["ticker"], "buy", r["shares"], r["entry"], who))
        elif r["action"] == "bought_more":
            out.append((r["date"], r["ticker"], "buy", r["added"], r["price"], who))
        elif r["action"] == "sold_part":
            out.append((r["date"], r["ticker"], "sell", r["sold"], r["exit"], who))
        elif r["action"] == "closed" and "exit" in r:
            out.append((r["date"], r["ticker"], "sell", r.get("shares_last", r["shares"]), r.get("exit_last", r["exit"]), who))
        elif r["action"] == "closed":
            out = [x for x in out if x[5] != who]
    return out


def compare(theirs, rows):
    """Day by day, stock by stock: Fidelity may split one order into many lines, so totals and average prices are compared.
    When you made several trades in a stock that day and the totals differ, it can't say which one is off."""
    def group(fills):
        out = collections.defaultdict(list)
        for f in fills:
            out[f[:3]].append(f)
        return out
    a, b = group(theirs), group(desk(rows))
    out = dict(same=0, differ=[], only_fidelity=[], only_desk=[], unclear=[], not_compared=[])
    if not a or not b:
        days = set()
    else:
        days = {d for d in (k[0] for k in [*a, *b]) if max(min(k[0] for k in a), min(k[0] for k in b)) <= d <= max(k[0] for k in a)}
    total = lambda fs: (sum(f[3] for f in fs), sum(f[3] * f[4] for f in fs) / sum(f[3] for f in fs))
    said = lambda fs: "{:g} @ {:.4f}".format(*total(fs))
    for key in sorted({*a, *b}):
        name = " ".join(key)
        if key[0] not in days:                              # the file, or the desk, doesn't reach that day
            out["not_compared"].append(f"{name}: {'Fidelity' if key in a else 'desk'} {said(a.get(key) or b[key])}")
            continue
        if key not in b:
            out["only_fidelity"].append(f"{name}: {said(a[key])}")
        elif key not in a:
            out["only_desk"].append(f"{name}: {said(b[key])}")
        else:
            (n, x), (m, y) = total(a[key]), total(b[key])
            if n == m and abs(x - y) < CLOSE:
                out["same"] += 1
            else:
                many = len({f[5] for f in b[key]}) > 1
                out["unclear" if many else "differ"].append(f"{name}: Fidelity {said(a[key])}, desk {said(b[key])}"
                                                            + (" over several trades" if many else ""))
    return out


def text(c):
    out = [f"The same in both: {c['same']}"]
    for key, what in (("differ", "Different"), ("unclear", "Can't tell which trade is off"), ("only_fidelity", "Only at Fidelity"),
                      ("only_desk", "Only on the desk"), ("not_compared", "Not compared, on days only one side covers: check these yourself")):
        out += [f"{what}: {len(c[key])}"] + [f"  {x}" for x in c[key]]
    return "\n".join(out + ["Nothing was changed. Correct the desk with scanner.py --add, --add-more, --close or --remove."])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    f = ap.parse_args().file
    try:
        print(text(compare(read(f), pos._rows(pos.PATH)[0])))
    except (OSError, ValueError) as e:
        ap.exit(1, f"Not compared: {e}\n")
