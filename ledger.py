"""Appends entries to LEDGER.md (private, this Mac only) under today's date heading."""
import datetime as dt
from pathlib import Path


def heading(day):
    return f"## {day:%b} {day.day}, {day.year}"


def append(text, day=None, path=None):
    """Add "- text" under today's "## Mon D, YYYY" section (created at the end if missing)."""
    day = day or dt.date.today()
    path = Path(path)
    try:
        body = path.read_text() if path.exists() else "# Trading ledger\n"
    except OSError:
        return
    h = heading(day)
    headers = [ln for ln in body.splitlines() if ln.startswith("## ")]
    add = ""
    if not headers or headers[-1].strip() != h:
        add += ("" if body.endswith("\n\n") else "\n" if body.endswith("\n") else "\n\n") + h + "\n\n"
    elif not body.endswith("\n"):
        add += "\n"
    try:
        with open(path, "a") as f:
            f.write(add + f"- {text}\n")
    except OSError:
        pass
