# Daily unit plays

Every morning a GitHub Action builds a betting card in `picks/latest.md` (plus a dated copy) and keeps a
graded record of every play in `picks/log.csv`.

## How a play is found

| Library | Role |
|---|---|
| [mberk/shin](https://github.com/mberk/shin) | Removes the vig from Pinnacle's lines with Shin's method to get each outcome's fair probability. Every play is priced off this. |
| [swar/nba_api](https://github.com/swar/nba_api) | Builds NBA power ratings (net rating, season + last 10, shrunk early season). NBA sides the model agrees with are kept, lukewarm ones are halved, and clear disagreements are dropped. |
| [georgedouzas/sports-betting](https://github.com/georgedouzas/sports-betting) | Trains a soccer 1X2 model on the last 3 seasons of the top 5 European leagues (football-data.co.uk), blends it 50/50 with the de-vigged market, and bets the best price on upcoming fixtures. |

1. Pull odds from [The Odds API](https://the-odds-api.com) for Pinnacle (sharp) and the US books.
2. Fair probability = Shin de-vig of Pinnacle's market. A play needs ≥2% EV at a US book on the **same line**, at odds no longer than +300.
3. Size = ¼ Kelly, where **1u = 1% of bankroll**. Rounded to 0.25u and capped at 3u.
4. Keep the best play per game and at most 12 a day. "No plays today" is a valid outcome.
5. The next morning, finished games are graded and the season W-L, units and ROI go at the top of the card.

## Setup (one time)

1. Get an API key at https://the-odds-api.com. The free plan (500 credits a month) covers about 5 sports a day: odds cost 3 credits per sport and grading costs 2.
2. In this repo, go to **Settings → Secrets and variables → Actions → New repository secret**. Set the name to `ODDS_API_KEY` and paste the key.
3. Open **Actions → Daily unit plays → Run workflow** to get today's card immediately.

## Tuning

Every setting is in `unitplays/config.py`, and each one can be overridden by an environment variable in the
workflow. Examples: `UP_SPORTS`, `UP_MIN_EV`, `UP_KELLY_MULT`, `UP_MAX_UNITS`, `UP_SOFT_BOOKS` (list only books you can actually use), `UP_SOCCER_LEAGUES`.

Run it locally with `pip install -r requirements.txt && ODDS_API_KEY=... python -m unitplays`. Run the tests with `python -m pytest`.

## Caveats

- Prices move. Only bet a play if your book still offers the listed price or better.
- stats.nba.com sometimes blocks cloud runners. When that happens, NBA plays are market-only and the card says so.
- Soccer plays from the sports-betting model are not graded automatically.
- A positive expected value doesn't guarantee a profit, and losing streaks are normal. This isn't financial advice.
