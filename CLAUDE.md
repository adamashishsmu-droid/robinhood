# Trading desk scanner

A scanner and review team for one trader, who places every order by hand on Fidelity. Goal: only surface
setups that follow the written rules on good data, and learn honestly whether those rules make money.

## Must hold
- Never place, change or cancel an order. Robinhood is for reading market data only.
- This repo is public. Never commit or print `LEDGER.md`, `positions.toml`, `local.toml`, `logs/` or `archive/`.
- Python does all grading and arithmetic. Models may fetch data and judge news, never produce a number.
- Missing or old data means NO, never a guess.
- The live reviews and the backtest share `rules.grade`. Don't add a second version of a rule.
- Risk limits are in `config.toml`; the same rules in words are in `RULES.md`. Change them together.

## Changing things
- Run `/verify` before calling any change done. Tests must never reach Claude, Yahoo or the real logs.
- The scalp rules are frozen for a trial (`TRIAL.md`). Changing one restarts it, so ask first.
- Any change to scoring, stops or sizing needs a fresh review of the diff (`/code-review`) before it's used.
- Judge a rule on days that weren't used to choose it, after costs, against the baseline, with a range.
- Commit or push only when asked. The scanner loads this folder at 8:25 CT, so never leave it broken overnight.
