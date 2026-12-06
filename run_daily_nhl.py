from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from nhl_common import (
    PACIFIC, START_DATE, fetch_games, fetch_skater_stats, fetch_standings,
    previous_season_id, season_id, target_date,
)
from nhl_goal_backtest import goal_shadow
from nhl_models import best_cards, build_player_pool, evaluate_games, goal_scorer_email
from nhl_publish import existing_publication, publication_book, publish_slate
from nhl_slate import delivery_deadline, first_puck, utc_now


def manifest(day, status, **extra):
    record = {"date": day.isoformat(), "status": status, **extra}
    dest = Path(os.getenv("NHL_RUN_MANIFEST", "nhl_run_manifest.json"))
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    tmp.replace(dest)
    print(json.dumps(record))
    return record


RECAP_TIMEOUT_SECONDS = 45
RECAP_MIN_HEADROOM_SECONDS = 300


def prepare_recap(deadline):
    """Try the recap before publishing, without risking the pregame picks."""
    if (deadline - utc_now()).total_seconds() < RECAP_MIN_HEADROOM_SECONDS:
        print("Skipping pre-send NHL recap to protect the pregame cutoff.")
        return
    try:
        subprocess.run([sys.executable, "-m", "nhl_results_tracker", "--recap-only"],
                       check=True, timeout=RECAP_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Pre-send NHL recap deferred ({type(exc).__name__}); continuing with picks.")


def run() -> dict:
    day = target_date()
    stamp = utc_now()
    is_dry = os.getenv("NHL_DRY_RUN") == "1"
    if day < START_DATE and os.getenv("NHL_ALLOW_PRESTART") != "1":
        return manifest(day, "prestart")
    if not is_dry and day != stamp.astimezone(PACIFIC).date():
        return manifest(day, "not-current-date")
    games = fetch_games(day)
    if not games:
        return manifest(day, "no-games")
    deadline = delivery_deadline(games)
    cutoff = first_puck(games)
    meta = {"first_puck_utc": cutoff.isoformat(), "send_before_utc": deadline.isoformat()}
    if stamp >= deadline:
        return manifest(day, "past-pregame-cutoff", **meta)
    book = None if is_dry else publication_book()
    if book and existing_publication(book, day):
        return manifest(day, "already-published", **meta)
    standings = fetch_standings()
    current = fetch_skater_stats(season_id(day))
    prior = fetch_skater_stats(previous_season_id(day))
    pool = build_player_pool({g.away for g in games} | {g.home for g in games}, current, prior)
    from nhl_availability import apply_availability
    pool, diagnosis = apply_availability(games, pool, day, as_of=utc_now())
    print(json.dumps({"date": day.isoformat(), "availability": diagnosis}, default=str))
    game_rows = evaluate_games(games, standings)
    goal_rows = goal_scorer_email(games, pool, day)
    cards = best_cards(games, game_rows, pool, day)
    if not goal_rows or not cards:
        raise RuntimeError("No verified NHL player output; did not publish stale or unverified picks")

    # Freeze both candidate choices before puck drop, even in dry runs.
    shadow = goal_shadow(goal_rows, games, pool, day, cards=cards)
    frozen = utc_now()
    if frozen >= deadline:
        return manifest(day, "past-pregame-cutoff", **meta)
    result = {"date": day.isoformat(), "generated_at_pacific": frozen.astimezone(PACIFIC).isoformat(),
              "games": game_rows, "goal_scorers": goal_rows, "best_cards": cards,
              "goal_shadow": shadow}
    if book:
        prepare_recap(deadline)
        try:
            if not publish_slate(book, day, game_rows, goal_rows, cards, cutoff, deadline):
                return manifest(day, "already-published", **meta)
        except TimeoutError:
            return manifest(day, "past-pregame-cutoff", **meta)
    Path("nhl_output.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    return manifest(day, "dry-run" if is_dry else "published",
                    games=len(game_rows), goal_picks=len(goal_rows), cards=len(cards), **meta)


if __name__ == "__main__":
    run()
