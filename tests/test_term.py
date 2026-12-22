import io
import logging
import re

import term

ANSI = re.compile(r"\033\[[0-9;]*m")
SAMPLES = [
    "market mixed {'SPY': '725.99/vwap 726.66'} | VIX 18.22 (+7.2%)",
    "  MSTZ     11.45  8/10", "  TSLL      9.76  fail EMA,ADX", "  NVDL     10.56  7/10",
    "AGENTS NO: SOXS scalp 7/10\nScore is 7/10, below the 8 needed.",
    "AGENTS GO: X scalp 9/10, buy 10 @ 5.00\nbody", "pushed: NO: SQQQ scalp 7/10",
    "PULLBACK TICKET\ntitle\nbody", "pullback: no ticket", "MONITOR MUU: near stop",
    "agents: skip TZA scalp (score)", "scanner started (all lanes); Ctrl+C to stop", "",
]


def test_text_unchanged_after_stripping_color():
    for m in SAMPLES:
        for lvl in (logging.INFO, logging.WARNING, logging.ERROR):
            assert ANSI.sub("", term.style_message(m, lvl)) == m


def test_formatter_matches_file_format():
    fmt, dfmt = "%(asctime)s %(message)s", "%H:%M:%S"
    rec = logging.LogRecord("scanner", logging.INFO, __file__, 1, "  %-5s %8.2f  %s", ("TSLL", 9.76, "8/10"), None)
    assert ANSI.sub("", term.ConsoleFormatter(fmt, dfmt).format(rec)) == logging.Formatter(fmt, dfmt).format(rec)


def test_no_color_off_terminal(monkeypatch):
    assert not term.enabled(io.StringIO())
    assert term.status_line("OK Scanner is running", io.StringIO()) == "OK Scanner is running"
    h = term.console_handler("%(message)s", None)
    assert type(h.formatter) is logging.Formatter or term.enabled(h.stream)
