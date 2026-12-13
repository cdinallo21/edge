# Edge

An NFL betting edge finder. It ranks player props, spreads, totals and moneylines by expected value across FanDuel, DraftKings, BetMGM, bet365, Fanatics, ESPN BET and Novig. It sizes saved bets in units from your bankroll and includes a live in-game terminal.

**Live site:** https://cdinallo21.github.io/edge/

## One-time setup

1. **Turn on Pages:** Settings → Pages → Source: *Deploy from a branch* → Branch `main`, folder `/ (root)` → Save.
2. **Add your odds key as a secret:** Settings → Secrets and variables → Actions → *New repository secret*. Name it `ODDS_API_KEY` and paste the key as the value.
3. **Run the first data pull:** Actions → *Update odds and stats* → *Run workflow*. It writes `data/odds.json` and `data/stats.json`, and the site picks them up on the next load.

## How data refreshes

- **Scheduled job** (`.github/workflows/update-data.yml`) runs Thu 6 PM ET (TNF through MNF) and Sun 11 AM ET (Sunday and Monday games). Edit `.github/run-now` to trigger a run anytime.
- **Each run** pulls game lines plus four prop markets for every game in the next 7 days, and nflverse game logs, defense vs. position and injury reports.
- **Credit cost:** 21 prop markets cost about 21 credits per game per run. A credit guard divides your remaining credits across the runs left in the month and drops the lowest-priority markets first. On the free tier (500/month) expect the core markets on most runs; a paid tier gets every market every run.
- **In-app pulls:** the Live and Data tabs can pull fresh prices from your browser with the key saved on the Data tab.

## Editing

The app is built from `src/`:

- `src/shell.html` holds the layout and styles.
- `src/app.js.tmpl` holds the logic.
- `src/snapshot_data.js` is the fallback data when `data/` is empty.

Run `python3 src/build_page.py` to rebuild `index.html`.

Information only, not betting advice. 1-800-GAMBLER.
