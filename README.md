# Scalp scanner (free)

Runs the lane 1 scalp checks from LEDGER.md every 5 minutes, 8:45 to 2:10 CT. When a setup
grades 8/10 or better (9/10 after 1:00), it sends a full ticket to your phone: shares, limit
price, OCO target and stop. **It never places orders.** You still buy on Fidelity.

Cost: $0. Data comes from Yahoo Finance (no account needed), phone alerts from ntfy (free app),
and it runs on your own computer.

## Setup (about 10 minutes, one time)

1. **Install Python 3.11 or newer** from python.org. On Windows, tick "Add Python to PATH".
2. **Get this folder onto your computer.**
3. **Install the libraries.** Open Terminal (Mac) or PowerShell (Windows) in this folder and run:
   ```
   pip install -r requirements.txt
   ```
4. **Set up phone alerts.**
   - Install the free **ntfy** app on your iPhone.
   - Make up a long random topic name, for example `my-scalps-x7k29qpl`.
   - In the app, tap + and subscribe to that topic.
   - Put the same name in `config.toml` as `ntfy_topic`.
   - Anyone who knows the topic name can read your alerts, so keep it random.
5. **Test the alert:** `python scanner.py --test-alert`. A push should show up on your phone.
6. **Test a scan:** `python scanner.py --once`. This prints every ticker with pass/fail.

## Daily use

```
python scanner.py
```

Start it before 8:45 CT and leave the window open. On days the market is closed it just waits.
Stop it with Ctrl+C. The computer has to stay awake: turn off sleep while it runs.

To run it automatically each weekday, add a scheduled job at 8:35 CT that runs
`python /path/to/scalp-scanner/scanner.py`. On a Mac use cron; on Windows use Task Scheduler.

## What it checks

These are the same numbers as LEDGER.md. All of them live in `config.toml`.

| Check | Rule |
|---|---|
| MUST: VWAP | Price above VWAP and no more than 5% above |
| MUST: EMA | 9 EMA above 20 EMA, price above both (5-min) |
| MUST: ADX | ADX(14) at least 20 |
| MUST: Volume | Last 5-min bar at least 100k shares or $3M |
| MUST: Spread | No more than 0.05% or 1¢ |
| GRADE: RSI | 50–72 |
| GRADE: RelVol | Last bar at least 1.2× the average of the previous 20 bars |
| GRADE: MACD | Histogram positive and not shrinking for 3 bars |
| GRADE: Stop/Target | Higher low in place, target no more than 3 ATR away |
| Market | Longs lose a point when SPY and QQQ are both below VWAP and their 9 EMA. Inverse ETFs lose a point when both are above. |
| VIX | VIX up more than 8% on the day halves the risk |
| Time | No tickets before 8:45 or after 2:10. After 1:00 a ticket needs 9/10. No tickets in the 15 min before a listed economic release. Push reminder to flatten at 2:20. |

Scoring starts at 10. Each failed GRADE costs 1 point, and so does the market being against
the trade. A failed MUST means no ticket.

**Ticket math:**
- Entry = ask + 5¢.
- Target = entry × 1.012.
- Stop = whichever is lower: just under the last 30 minutes' low, or 1 ATR below entry.
- Shares = $50 ÷ (entry − stop), capped at $4,000 of stock.

## Checking it against the chat

The indicator math was checked against Robinhood's values for TQQQ on Dec 21, 12:15 CT:

| | Robinhood | Scanner |
|---|---|---|
| EMA 9 | 53.6848 | 53.6848 |
| EMA 20 | 53.6123 | 53.6124 |
| ADX | 15.77 | 15.81 |
| RSI | 54.85 | 54.63 |
| MACD histogram | 0.0265 | 0.0269 |
| VWAP | 53.728 | 53.727 |

Run the tests with `python -m pytest -q`.

For the first week, run it next to the chat scans and compare. Every scan is saved in
`logs/scan_log.csv`, and `logs/scanner.log` has the full output.

## Limits

- **Yahoo is unofficial.** Quotes can lag a few seconds, and Yahoo can block heavy use. If data
  stops, you get one push for the day and the scanner keeps retrying.
- **Bid/ask from Yahoo is sometimes missing.** The ticket then says to check the spread on
  Fidelity before buying.
- **Holidays and economic releases are typed into `config.toml`.** Add release times (CPI,
  jobs, Fed) each week, and check the holiday list against the NYSE calendar.
- **Only lane 1 (scalps) for now.** Swing, earnings and pullback lanes still go through the
  chat and the 8:45 scheduled scan.

## Optional: Claude review (still $0 extra)

If Claude Code is installed and logged in on this computer, set `[claude] enabled = true`.
When a ticket fires, it asks Claude to check news and reply TAKE or SKIP as a second push.
This uses your Claude plan's normal usage, with no API bill.
