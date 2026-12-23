# Scalp trial

**Question:** do the live scalp rules make money after costs, and more than a naive rule does?

**Where it stands:** on the 58 days used to choose the rules, they averaged +0.058R after 1¢ of costs
(95% range −0.021 to +0.135). That range includes zero, and testing rules on the days that picked them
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

**Pass:** after costs, the 95% range is above zero for the live rules *and* for their lead over the baseline.
**Fail:** anything else. Stop the lane, or cut it to half risk ($25) as a hobby-sized trade.

If the edge really is +0.058R, 120 days has only about a 58% chance of proving it (about 33% at 60 days).
So a fail means "not shown to work", not "shown not to work". Extending the trial until it passes would
make a pass meaningless.

## Stop early
- Real scalps lose $500 in total from Dec 24, 2026.
- The typical (median) fill is more than 2¢ over the ask, once there are 20 linked fills.

Bull ETFs are reported on their own as well, because they were the weaker half (+0.010R after 1¢).

Run `python3 trial.py` for the current numbers.
