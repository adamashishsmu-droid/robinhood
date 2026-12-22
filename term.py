"""Terminal colors for the scanner's console output (presentation only).

Colors are added only when the output is an interactive terminal (VS Code's
terminal), never in logs/scanner.log or the auto-start output files, and never
when NO_COLOR is set. The text itself is never changed: strip the color codes
and you get exactly the same characters.
"""
import logging
import os
import re
import sys

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN = (f"\033[{n}m" for n in (31, 32, 33, 34, 35, 36))

HEADERS = ("TICKET", "PULLBACK TICKET", "PULLBACK WATCH", "AGENTS", "BRIEF", "IDEAS", "REVIEW",
           "MONITOR", "RECAP", "EVENING", "MORNING LISTS")
ROW = re.compile(r"^(  )(\S+)(\s+)([\d.]+)(  )(.*)$")          # "  TSLL      9.76  fail EMA,ADX"
SCORE = re.compile(r"^(\d+)/10$")


def enabled(stream):
    return not os.environ.get("NO_COLOR") and hasattr(stream, "isatty") and stream.isatty()


def c(text, *codes):
    return "".join(codes) + text + RESET if codes else text


def verdict_color(text):
    """Color a GO / NO word wherever it starts a header title."""
    return re.sub(r"\b(GO)(:)", lambda m: c(m.group(1), BOLD, GREEN) + m.group(2),
                  re.sub(r"\b(NO)(:)", lambda m: c(m.group(1), BOLD, RED) + m.group(2), text))


def style_message(msg, level=logging.INFO):
    first, nl, rest = msg.partition("\n")
    if level >= logging.ERROR:
        return c(msg, RED)
    if level >= logging.WARNING:
        return c(msg, YELLOW)
    m = ROW.match(first)
    if m and not nl:
        lead, tk, gap, px, sep, status = m.groups()
        s = SCORE.match(status)
        if s:
            st = c(status, BOLD, GREEN) if int(s.group(1)) >= 8 else c(status, YELLOW)
        else:
            st = c(status, DIM, RED)
        return lead + c(tk, BOLD) + gap + px + sep + st
    for h in sorted(HEADERS, key=len, reverse=True):
        if first == h or first.startswith(h + " ") or first.startswith(h + ":"):
            head = c(h, BOLD, CYAN) + verdict_color(first[len(h):])
            return head + nl + (c(rest, DIM) if rest else "")
    if first.startswith("market "):
        return c("market", BOLD, BLUE) + first[6:] + nl + rest
    if first.startswith("pushed:"):
        return c("pushed:", MAGENTA) + verdict_color(first[7:]) + nl + rest
    if first.startswith("agents:"):
        return c(msg, DIM)
    return msg


class ConsoleFormatter(logging.Formatter):
    """Same format string as the file log; adds color codes around parts of it."""

    def format(self, record):
        plain = super().format(record)
        stamp = self.formatTime(record, self.datefmt)
        msg = record.getMessage()
        if record.exc_info or not plain.startswith(stamp + " ") or plain[len(stamp) + 1:] != msg:
            return plain
        return c(stamp, DIM) + " " + style_message(msg, record.levelno)


def console_handler(fmt, datefmt):
    """A StreamHandler for stderr, colored only when stderr is a terminal."""
    h = logging.StreamHandler()
    h.setFormatter(ConsoleFormatter(fmt, datefmt) if enabled(h.stream) else logging.Formatter(fmt, datefmt))
    return h


def status_line(line, stream=None):
    """--status lines start with 'OK ', '!! ' or '-- '; color just that marker."""
    stream = stream or sys.stdout
    if not enabled(stream):
        return line
    for mark, codes in (("OK ", (BOLD, GREEN)), ("!! ", (BOLD, RED)), ("-- ", (DIM,))):
        if line.startswith(mark):
            return c(mark, *codes) + line[len(mark):]
    if line.startswith("Scanner status at "):
        return c(line, BOLD)
    return line
