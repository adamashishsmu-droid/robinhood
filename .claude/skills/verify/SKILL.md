---
name: verify
description: Prove the trading desk works end to end (raw data to push text), after any code or rule change and before every commit.
---

Run `python3 verify.py` from the project folder. It takes a few seconds, sends nothing and spends no Claude usage.

- **FAIL:** fix the cause, not the check. Report it with the output if you can't.
- **SKIP:** say which check was skipped and why. A skip isn't a pass.
- **trial fails:** a scalp rule or its grading code changed. Undo it, or ask the user whether to restart the
  trial. Never update `trial.toml` on your own.

To test the live Robinhood fetch as well (uses one small Claude call), run
`python3 agents.py --grade SOXL scalp`.
