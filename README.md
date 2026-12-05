# Daily NHL Picks

Statistics-only daily NHL model modeled on the established MLB/NFL pipeline:

1. GitHub Actions verifies the official regular-season slate and active rosters.
2. The model publishes three fresh summary tabs to Google Sheets.
3. Apps Script checks hourly and sends each email once per Pacific slate date.

## Emails

- **Game Picks:** every regular-season game, ranked by model confidence.
- **Goal Scorers:** one player from each of the five strongest available games. First the five games are selected using their strongest scorer candidate; then each selection is deterministic-random from that game's top three candidates. On slates under five games, one pick is sent for every available game.
- **Best Cards:** up to three games, each with a seven-pick card: game winner, one goal scorer from each team, two assist candidates, and two shots-on-goal candidates. One- and two-game slates send one and two cards.

No betting lines are ingested or used.

## Production start

Scheduled production is gated until **2026-09-29**, the first day of the 2026-27 regular season. Preseason games are excluded by NHL `gameType=2` validation.

## Required GitHub secret

- `NHL_SPREADSHEET_ID`: ID of the Google workbook shared with that service account.

Google authentication uses the same keyless Workload Identity Federation provider and service account as the NFL model. No downloaded JSON key is required.

The workflow runs at 13:05, 13:35, and 14:05 UTC. Multiple attempts cover Pacific daylight/standard time and transient upstream failures. Apps Script sent markers prevent duplicate emails.

## Google Sheets / Apps Script

Create or choose a Google Sheet, share it with the service-account email, and save its ID as `NHL_SPREADSHEET_ID`. Add `apps_script/NhlDailyEmails.gs` to the bound Apps Script project. Set the Script Property `NHL_EMAIL_TO`, then run `installNhlEmailTrigger()` once and authorize Gmail/Sheets access.

Generated tabs:

- `NHL Game Email Summary`
- `NHL Goal Scorer Email Summary`
- `NHL Best Card Email Summary`

## Manual validation

Use **Actions → Daily NHL Picks → Run workflow** with a target date. Before September 29, add repository variable `NHL_ALLOW_PRESTART=1` only for deliberate testing, or test a prior regular-season date locally with `NHL_DRY_RUN=1`.

## Model v1.0

- Game score: points percentage, goal differential per game, recent form, and home ice.
- Player goal score: goal rate (72%), shot generation (18%), and points rate (10%).
- Assist score: assist rate (72%) and points rate (28%).
- Shot score: shots per game.
- Early season: current statistics gradually replace prior-season statistics through 20 games, capped at 75% current-season weight to reduce small-sample volatility.
- Random picks are seeded by date and game, so retries reproduce the same selections.

## Pregame safety, delivery and results

- The first-puck time comes from the official slate. Generation and email
  both stop ten minutes before the first game. A non-current date and a day
  with no games are deliberate skips, not stale-sheet failures.
- The scheduled publisher has an early attempt and a backup. A dated
  publication marker, summary row counts, and atomic Sheets publication
  distinguish a complete slate from a partial write. The bound **NHL Daily
  Emails** Apps Script checks the same marker and sends once per report per
  date. The original emails and small-slate limits are unchanged.
- Today's dressed skaters are preferred. Before that list exists, require
  the most recent completed appearance and exclude definite unavailability
  from date-matched NHL lineup/status reports and fresh explicit ESPN OUT/IR
  entries. Mere day-to-day status is not an automatic exclusion.
- Player IDs are recorded separately, without changing the historical
  archive columns. Boxscore errors and uncertain legacy name matches are
  not losses or confirmed DNPs. Grading is independent of pick delivery.
  The confirmed late Dec. 1, 2026 slate remains archived but is excluded
  from newly built results summaries and should not be used in model tests.
- Goal-scorer selection has not changed. Successful artifact snapshots now
  include a paired same-game test of the current choice and the highest
  ranked eligible candidate. Compare only pregame snapshots and final box
  scores (`python nhl_goal_backtest.py path/to/nhl_output.json ...`).
  Archived emails do not contain the counterfactual candidates. Collect a
  forward sample before changing scoring or claiming better performance.

### Missed-schedule fallback

The morning delivery watchdog is independent of the GitHub cron. When the
existing NHL reports have no current publication and a run is not already
active, it can create one dated `nhl-delivery-recovery/YYYY-MM-DD` branch
from current `main`. The owner-only recovery workflow accepts today's
Pacific date, starts the existing publisher on `main`, and needs no saved
credential. Scheduled and recovery runs share one concurrency group. The
publication log and mailer's per-date guards still prevent duplicate output,
and the pregame cutoff applies to every path. This does not change the picks.
