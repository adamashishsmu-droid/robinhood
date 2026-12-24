# Trading desk scanner (free)

Runs the LEDGER.md checks for all four lanes and pushes to your phone through ntfy.
**It never places orders.** You trade on Fidelity.

**How you use it:** when the scanner flags a setup, the Claude agent team re-checks it on Robinhood's
data and pushes **GO** with the exact Fidelity ticket, or a silent **NO** with the reason (see
"Claude agent team" below). While `go_pushes = false` in config.toml, a GO arrives as "Test only" with no ticket. With the agents turned off, or if a review fails, you get a heads-up like
"Check with Claude: TQQQ scalp ~8/10" instead. That means a *possible* setup, not a buy: open the
Claude chat and send "check TQQQ scalp".

The scanner's first pass is deliberately a little loose (scores one point under the real scalp bar;
price up to 1% under Yahoo's VWAP; volume and spread unchecked) because Yahoo's intraday volume is
wrong for many ETFs. Setups under the real bar are listed on the dashboard without a review.
Position monitor and evening alerts are price-based and can be acted on directly.

| Lane | What the scanner does | When (CT) |
|---|---|---|
| 1. Scalp | Full checks on 5-min bars, ticket with shares / limit / OCO | Every 5 min, 8:45–2:10 |
| 4. Pullback swing (info only) | Full checks on daily bars; the best one is listed on the dashboard, no push | 8:50, 10:00, 11:30, 1:30 |
| 2. Catalyst swing | Technical MUSTs only. The candidate list goes to you (or Claude) to find the catalyst | 8:40 |
| 3. Earnings swing | List of uptrending names with earnings within a week | 8:40 |
| Position monitor (runs first) | Near stop or target, +1R (move stop to breakeven), price watches | Every 5 min, 8:30–3:00 |
| Evening check | Close below 50 SMA (pullback exit), time stops, P&L summary, tomorrow's pullback watchlist | 3:10 |
| Save price bars | Keeps the day's 5-minute bars for backtests | After the evening check |
| Flatten reminder | "Flatten scalps by 2:25" | 2:20 |

Cost: $0. Data comes from Yahoo Finance, phone alerts from the free ntfy app, and it runs on your Mac.

## First-time setup (Mac)

```
curl -L -o ~/Downloads/scanner.zip https://codeload.github.com/adamashishsmu-droid/robinhood/zip/refs/heads/scalp-scanner
unzip -oq ~/Downloads/scanner.zip -d ~ && mv ~/robinhood-scalp-scanner ~/scalp-scanner
cd ~/scalp-scanner && pip3 install -r requirements.txt
```

Your private settings live in `local.toml` and your trades in `positions.toml`. Updates never
replace either file. To create local.toml:

```
printf '[alerts]\nntfy_topic = "YOUR-TOPIC"\n' > local.toml
```

## Updating to a new version

```
bash ~/scalp-scanner/update.sh
```

It gets the latest version from GitHub, runs its tests in a temporary folder, and only then switches to it and
restarts the scanner and dashboard if they auto-start. If a test fails, your copy stays as it was.

## Daily use

```
cd ~/scalp-scanner && python3 scanner.py
```

With auto-start on (below) you can skip this. Otherwise start it before 8:35 CT and leave the Terminal window open until about 3:15. Keep the Mac awake
while it's plugged in. Stop it with Ctrl+C.

### Auto-start (no Terminal needed)

```
cd ~/scalp-scanner && bash install_autostart.sh
```

After that the scanner starts by itself at 8:25 CT Monday to Friday, keeps the Mac awake while it
runs, and stops after the 3:10 evening check. On market holidays it exits right away. If the
scanner folder is somewhere else, such as the Desktop, the installer moves it to `~/scalp-scanner`
(macOS won't let background jobs read the Desktop) and leaves a shortcut in the old spot.

- Start it now on a weekday: `launchctl kickstart gui/$(id -u)/com.tradingdesk.scanner`
- Watch it: `tail -f ~/scalp-scanner/logs/scanner.log`
- Wake a sleeping Mac in time (optional): `sudo pmset repeat wakeorpoweron MTWRF 08:20:00`
- Turn it off: `bash ~/scalp-scanner/uninstall_autostart.sh`

Only one copy runs at a time. If you start it by hand while the auto-start copy is running, the
second one says so and quits, so you never get double alerts. The Mac must be on, plugged in, and
logged in, with the lid open.

## Telling it about your trades

The monitor only knows what you add. **Run --add after every fill and --close after every exit**
(or use the dashboard or the phone commands below).

```
python3 scanner.py --add TICKER LANE SHARES ENTRY STOP TARGET [OPENED-DATE]
python3 scanner.py --add MUU earnings 60 16.52 12.56 21.48 2026-12-17
python3 scanner.py --close MUU 21.48        # exit price, so the journal records P&L
python3 scanner.py --close MUU 5.10 sure    # only when it says the price looks wrong but it's right
python3 scanner.py --move-stop MUU 16.52    # after you replace the OCO on Fidelity
python3 scanner.py --watch MU above 806 "MUU recovery level"
python3 scanner.py --unwatch MU
python3 scanner.py --positions            # live P&L
```

LANE is one of: scalp, catalyst, earnings, pullback, hold. For a holding with no stop or target,
use 0 for both. When you move a stop to breakeven, run --move-stop; the +1R alert prints the
exact command.

### Phone commands (iPhone Shortcuts)

Shortcuts can send these to a private ntfy topic (`topic` under `[commands]` in local.toml).
Replies arrive as normal alerts. They only read data or log what you already did on Fidelity.

| Command | What it does |
|---|---|
| `status` | Scanner health and agent reviews left |
| `scan` | A fresh scalp scan |
| `check TICKER [lane]` | Full agent review, up to 10 a day, separate from the scanner's reviews |
| `bought TICKER PRICE [SHARES]` | Logs a fill, with stop, target and shares from a GO that reached your phone in the last 30 minutes (swings: today's GO, but send the shares) |
| `sold TICKER PRICE` | Logs the exit with P&L |
| `skip TICKER [DAYS]` | No new-setup alerts for it: rest of today for scalp ETFs, 7 days for other stocks, or DAYS. Takes up to 5 tickers |
| `unskip TICKER` | Brings it back early |

### Skipping a stock you passed on

```
python3 scanner.py --skip UPS        # no UPS alerts for 7 days
python3 scanner.py --skip UPS 14     # or pick the number of days
python3 scanner.py --unskip UPS      # bring it back early
```

This covers scalps as well as swings. Alerts on a position you already hold keep coming.

### After Claude checks the morning lists

The agents review up to 3 morning ideas on their own and mark those checked. When you send the rest
of the 8:40 lists to Claude, it replies with a line like this. Paste it into Terminal:

```
python3 scanner.py --checked DIS CSCO FTNT PANW IBM MCD ANET V
```

Those names stay out of the morning push for the rest of the day and come back tomorrow (`--days 5` hides them 5 more days). If nothing new
qualifies, the morning push doesn't go out at all. `--unchecked` clears the list. Restarting the
scanner no longer re-sends anything it already sent today.

### Big-move alerts on what you hold

Every 5 minutes during market hours it checks each stock in positions.toml against
yesterday's close. When one moves 1, 2 or 3 times its normal daily range (14-day ATR), up or
down, you get a push: "Big move: AMAT +5.8% (2.0 ATR), check with Claude". Send Claude
`check AMAT move`. If a 1+ ATR rally gives back half, you get one "rally fading" push.
Each level fires once a day. Change the levels in config.toml under [moves].

### Daily recap (2:30 CT)

Thirty minutes before the close (2:30 CT, or 11:30 on half days) you get one push: every alert
today, trades you logged (opened/closed), each holding's move and P&L, today's change in
dollars, what you checked/skipped, and what's still to come. Preview it any time with
`python3 scanner.py --recap` (add `--push` to send it). Turn it off with `daily_recap = false`.

### Health check

```
python3 scanner.py --status
```

Shows whether it's running, auto-start, today's schedule, what was sent, live prices and how far
each holding has moved. Paste the output to Claude if anything looks off.

## Dashboard on your iPhone (works away from home)

A page served by your Mac: scanner status, positions with live P&L and today's move, today's
alerts with "Copy for Claude" buttons, the morning list with "Mark all checked", and forms for
skip / add / close. It never places orders. Your Mac must be on and awake for it to load.

1. Install **Tailscale** (free) on the Mac (tailscale.com/download or the Mac App Store) and on
   your iPhone (App Store). Sign in to both with the same account. This makes a private link
   between them, so the page works on cellular without being public on the internet.
2. In the scanner folder:
   ```
   bash install_dashboard.sh
   ```
   Click **Allow** if macOS asks about incoming connections. It prints two links.
3. Open the **phone link** in Safari on your iPhone, then Share → **Add to Home Screen**. It now
   opens like an app. The link carries a private key: don't share it or put it in the chat. If it gets out, run
   `python3 dashboard.py --new-key`, restart the dashboard with the command it prints, and open the new link once.
4. Tapping any ntfy notification now opens the dashboard, and the morning-list notification has
   a **Mark all checked** button. The key isn't in the notification; the button works for that day only.

If you install Tailscale after the dashboard, run `python3 dashboard.py --setup` and then
`launchctl kickstart -k gui/$(id -u)/com.tradingdesk.dashboard`.

## VS Code / Antigravity

File → Open Folder → your home folder → `scalp-scanner`. The dashboard opens in a VS Code tab
by itself (the first time, click **Allow** when VS Code asks about automatic tasks). To reopen
it: **Terminal → Run Task… → Dashboard in VS Code**, or Cmd+Shift+P → "Simple Browser: Show" →
`http://localhost:8765`. Run Task also has: Status check, Mark checked, Skip, Add/Close a
position, Update scanner, Watch the log. The terminal inside the editor (Ctrl+`) takes every command here.

To update, run `bash update.sh` or the **Update scanner** task.

## Claude agent team (GO / NO verdicts)

When the scanner flags a setup, a team of Claude agents reviews it on **Robinhood data** and the
push says **GO** (with the exact Fidelity ticket) or **NO** (with the reason). Runs on this Mac with
`claude -p` on your Claude plan; see agents.py.

| Agent | Job | When |
|---|---|---|
| Scanner (Python) | flags possible setups | every 5 min |
| Grader (Python) | scalps and pullbacks: an agent fetches Robinhood bars and quotes, Python does every check, score and stop | each alert |
| Verifier | lane 2 only: a model judges the checks, Python adds up the score | morning ideas |
| News & catalyst | Yahoo headlines (fetched by Python), earnings dates, web search | each alert |
| Risk manager (Python) | shares, $ risk, caps, same-stock rule | each alert |
| Orchestrator | GO or NO; code overrules any GO that breaks a hard rule | each alert |
| Morning ideas | reviews up to 3 catalyst ideas | 8:40 CT |
| Market brief | SPY/QQQ/VIX, today's releases | 8:35 CT |
| Performance | short review of the day | after the evening check |

Scalps are graded by the same function the backtest uses (`rules.grade`). If the data is missing or old,
the answer is NO, never a guess. The same goes for news: if no source could be reached, or there is a halt or a
share offering, it's a NO. Python checks your positions, today's loss limit, the entry cutoff, releases and the
$600 swing cap again right before the verdict, for phone checks too.

**Turning GO alerts on:** set `go_pushes = true` under `[alerts]` in config.toml and restart the scanner. While
it's false, reviews run and are saved, but no push has a ticket and no fill is linked to a GO.

Read-only by design: every call uses `--permission-mode dontAsk`, an approved list of read tools,
and a block list of every order/cancel/alert/watchlist/account tool. Agents cannot trade.
Up to `daily_cap = 21` reviews a day (config.toml `[agents]`): 15 for scalps, unlocked gradually
through the scalp window, 3 for morning ideas and 3 kept for swings. When they run out you get one
notice, and later setups only show on the dashboard. Stocks you already hold aren't reviewed. Try one by hand: `python3 agents.py --review UPS pullback`.

## Run any job by hand

```
python3 scanner.py --once        # scalp scan
python3 scanner.py --pullback    # pullback scan
python3 scanner.py --morning     # catalyst + earnings lists
python3 scanner.py --evening     # evening check
python3 scanner.py --check SOXL SQQQ   # VWAP data check against Fidelity / Robinhood
python3 scanner.py --test-alert
```

Add `--push` to `--pullback`, `--morning` or `--evening` to also send the result to your phone.

## Rules

Every number is in `config.toml`, with the same values as LEDGER.md.

**Lane 1, scalp**
- MUSTs: price above VWAP and no more than 5% above it; 9 EMA above 20 EMA, with price above both; ADX(14) at least 20; spread no more than 0.05% or 1¢ (2¢ under $50); trade with the market (bull ETFs only when SPY and QQQ are risk-on, inverse ETFs only when they aren't).
- GRADEs: RSI 50–72; relative volume at least 1.2×; MACD histogram positive and not shrinking for 3 bars; a higher low, with the target no more than 3 ATR away.
- Needs 7/10, or 8/10 after 1:00. NVDL, TSLL, TSLQ, MSTU and ERY need 9/10 all day.
- Ticket: entry = ask + 5¢, target +1.2%. The stop is the lower of the 30-minute low and 1 ATR below entry. Risk is at most $50 and the position at most $4,000.
- VWAP is taken from 1-minute bars. If price is within 0.2% of VWAP, the ticket tells you to confirm on Fidelity.

**Lane 4, pullback swing (unproven, info only)**
- The good backtest result didn't hold up on stocks outside the list, so setups get no review and no buy push. They're listed on the dashboard under Agent reviews. A check you ask for still runs and says "Info only". `pullback_go = true` under `[alerts]` in config.toml turns the pushes back on.
- MUSTs:
  - 20 SMA above a rising 50 SMA (higher than 10 days ago).
  - Price within 3% of the 20 SMA, or touched it in the last 3 sessions, and above the 50 SMA.
  - Daily ADX at least 20.
  - Trading above the prior day's high.
  - No earnings within about 15 trading days.
  - Average volume at least 1M shares; price at least $10.
  - At least 1.5R to T1, the prior swing high.
- GRADEs: RSI 40–55 and rising; lighter volume on the pullback than on the advance; the pullback gave back no more than 50% of the advance; stop 1–1.5 ATR away and under the pullback low; SPY and QQQ above their 20-day SMAs with VIX under 20; the sector ETF above its 20 SMA.
- Ticket: risk up to $300, position at most `max_position`, GTC OCO with a plain stop. One pullback at a time; combined open risk in lanes 2 + 4 at most $600.
- After entry: move the stop to breakeven at +1R; exit on a daily close below the 50 SMA; time stop after 15 trading days.

## How trades are tracked

Every flagged setup gets an ID and a rule version in `logs/signals.jsonl`. When you log a buy within 30
minutes of a GO that reached your phone, the trade is linked to it and keeps the planned entry, stop and target, so R is known even
if you don't place a stop. Without a recent GO it's logged as your own idea. Closed scalps record slippage
against the ask and whether they were held overnight.

`python3 desk_stats.py 20` shows where setups dropped out over the last 20 days (not reviewed, NO and why, GO,
bought) and how long reviews take.

## When something fails

- A daily job (brief, lists, recap, evening check, saving bars) that fails is tried up to 3 times, about 5
  minutes apart. If it still fails you get one push, and the rest of the day goes on.
- A push is tried 3 times. If it never arrives, the dashboard marks it, and one push lists what you missed once
  the connection is back.

## Checking that it all works

`python3 verify.py` runs the tests, checks RULES.md against the settings, replays data from raw reply to
push text, compares live and backtest grades on saved bars, and breaks things on purpose to make sure bad
data is blocked. It sends nothing. GitHub runs it on every push too. `python3 agents.py --grade SOXL scalp` tests the live Robinhood fetch.

## Limits

- **Yahoo data is unofficial.** It can lag a few seconds or be blocked for a while. If no data
  comes back, you get one push for the day and it keeps retrying.
- **Yahoo sometimes leaves out bid/ask or earnings dates.** The ticket then tells you to check them yourself.
- **Lanes 2 and 3 are lists, not tickets.** Whether a catalyst is real takes judgment, so send the lists to Claude to grade.
- **Holidays and economic releases are typed into `config.toml`.** Add CPI, jobs and Fed times each week.

## Backtest

`python3 backtest.py` replays lane 4 (pullback) on 2 years of daily bars with the scanner's own checks and exit rules, saves `logs/backtest.json` and shows it on the dashboard. `--no-breakeven` tests the rules without the +1R stop move. It doesn't cover the other lanes: catalyst and earnings swings need news.

`python3 scalp_backtest.py` replays lane 1 (scalp) on saved 5-minute bars and compares the live rules
with a naive baseline, after 0, 1 and 2 cents of costs. `--since 2026-12-23` uses only days the
rules weren't chosen on, and `--until DATE` leaves out later ones. Live reviews use the same checks, score and stop.

The current scalp rules came from the first version of this test (Oct 1 to Dec 22, 2026). With the errors in
that version fixed, they averaged +0.076R per trade after 1¢ of costs and +0.057R after 2¢ on those days. Both
95% ranges include zero, so the edge isn't proven.

**The trial:** the scalp rules are frozen while they're tested on days that didn't pick them. The terms are
in [TRIAL.md](TRIAL.md). `python3 trial.py` shows real fills, slippage and the test so far, and decides each
review once it's due.

Every run of either backtest is kept in its own file under `archive/runs/` with the commit, settings and
a fingerprint of the data.

**Saved price bars:** Yahoo only keeps about 60 days of 5-minute bars, so after the evening check the
scanner saves the day's bars for the scalp tickers, SPY and QQQ in `archive/bars_5m/`. Missed days are
filled in on the next run. Run `python3 research_store.py` to do it by hand. `archive/` stays on this Mac
(gitignored), so back it up yourself.
