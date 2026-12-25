# Scalp trial

**Question:** do the live scalp rules make money after costs, and more than a naive rule does?

**Where it stands:** on the days used to choose the rules, they averaged +0.076R after 1¢ of costs
(95% range −0.005 to +0.148; +0.058R with the first version of the test). That range includes zero, and testing rules on the days that picked them
flatters them. The edge isn't proven.

## Frozen terms
- **Rules:** the scalp version in `trial.toml`. Any change to a scalp rule restarts the trial.
- **Main test:** `scalp_backtest.py` on days from Dec 23, 2026, which played no part in choosing the rules.
  It sees every setup, so it learns much faster than real trades do.
- **Baseline:** buy any bar that agrees with the market, with the same stop, target and exit.
- **Costs:** 1¢ a share round trip, or your real typical slippage if that's higher. 2¢ is the stress case.
- **Real trades:** they measure fills, slippage and discipline. There will be too few to prove an edge.
  Trades held overnight are reported separately, because the backtest never holds overnight.

## Reviews
| Date | What it decides |
|---|---|
| Jan 7, 2027 | Execution only: are fills linked, and what is the real slippage? Not a verdict on the edge. |
| Mar 22, 2027 (60 trading days) | Stop taking scalps if the live rules average 0R or less after costs. |
| Jun 16, 2027 (120 trading days) | Pass or fail. |

`python3 trial.py` makes each decision the first time you run it after that day's bars are saved. It uses data
up to the review date and nothing later, even if you run it late, and the decision never changes. It refuses
to decide if a scalp rule changed or any 5-minute bar is missing without an explanation. Any other run is progress, not a verdict.

**Pass:** after costs, the 95% range is above zero for the live rules *and* for their lead over the baseline.
**Fail:** anything else. Stop the lane, or cut it to half risk ($25) as a hobby-sized trade.

If the edge really is +0.058R, 120 days has only about a 58% chance of proving it (about 33% at 60 days).
So a fail means "not shown to work", not "shown not to work". Extending the trial until it passes would
make a pass meaningless. (Those chances were worked out with the first version of the test.)

## Stop early
- Real scalps lose $500 in total from Dec 24, 2026.
- The typical (median) fill is more than 2¢ over the ask, once there are 20 linked fills.

A stop is permanent. It's saved the moment it's reached, every scalp review after it is a NO, and later winners
don't undo it. The one exception is a stop caused by a wrong entry: correct the trade in `logs/trades.jsonl`, then
run `python3 trial.py --undo-stop "what was wrong"`. It refuses if the corrected trades reach a limit anyway, or
if a review made the decision. What was undone stays on file.

Bull ETFs are reported on their own as well, because they were the weaker half (+0.010R after 1¢).

## Dec 23, 2026: the test was corrected before any result was seen
The rules, dates, costs and pass marks above didn't change. How the backtest works out a trade did. These were
errors, found by an outside review, and they were fixed without running the test on any day after Dec 22:
- Each trade pays costs on its own stop distance. Before, every trade of a stock used that stock's typical
  winning trade, which made costs look too high. This is most of the change below.
- Half days use their own hours, there is no entry in the 15 minutes before a release or when the next
  5 minutes had no trades, and the score needed is the one in force when the bar ends.
- The first bar can't hit the target unless it opened at the ticket price or lower. A bar that opens under the
  stop is sold at that price.

| Oct 1 to Dec 22, 2026 | Trades | After 1¢ | 95% range | After 2¢ |
|---|---|---|---|---|
| First version | 1,090 | +0.058R | −0.021 to +0.135 | +0.020R |
| Corrected | 1,073 | +0.076R | −0.005 to +0.148 | +0.057R |

The corrected baseline averages −0.002R after 1¢, and the live rules' lead over it is +0.079R (+0.019 to +0.134).
These are still the days that picked the rules, so none of this is proof.

## Dec 24, 2026: four choices made before any trial result was looked at
The rules, dates, costs and pass marks didn't change. An outside audit raised these, and the owner approved them.
Only results from days up to Dec 22 were used to discuss them.
1. **The registered test (method 2) decides.** A second one (method 3) is shown beside it for information. It decides only
   when the scanner really scans (8:45 to 2:05, or 11:05 on half days), won't buy in a bar with no trades, and calls a
   trade unresolved if a missing bar could hide its stop or its exit.
2. **If the two disagree, method 2 still decides,** and the review says they disagree.
3. **A review waits until the prices are complete.** Every 5-minute bar must be saved, or Robinhood must have confirmed
   that nothing traded in it. A day can be left out only if it really has a hole, and with a written reason:
   `python3 trial.py --without DAY --because "why"`. That day also stays out of the final review and feeds no later
   indicator. Real trades and the $500 stop still count on such a day.
4. **Unrounded numbers are compared with the pass marks.** Rounding is only for reading.

Each decision is saved with what it rests on: method, settings, costs, a fingerprint of the prices, and days left out.

**Trades bought or sold in pieces** (Dec 24, before any such trade). One position is one trade, however many fills it took. It counts
towards the $500 limit when its last share is sold, with its whole P&L. Its slippage counts once, at the first fill. The daily loss limit counts
each piece when it's sold.

Run `python3 trial.py` for the current numbers.
