"""Freeze a paired NHL goal-scorer comparison before kickoff; grade later.

Example: python nhl_goal_backtest.py downloaded-run-*/nhl_output.json
Never reconstruct past candidates from current standings, rosters or statistics.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from math import comb
from pathlib import Path
from typing import Any, Callable, Iterable

from nhl_common import Game, WEB_API, get_json


def _pick(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("player_id", "name", "team", "goal_score")}


def goal_shadow(rows: list[dict[str, Any]], games: list[Game],
                pool: dict[str, list[dict[str, Any]]], day: date, *,
                cards: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """Keep the exact published games and baseline picks; change only top-three selection."""
    by_game = {g.game_id: g for g in games}
    result = []

    def add(choice, game, section, team, eligible):
        eligible = sorted(eligible, key=lambda p: (-p["goal_score"], p["player_id"]))
        top = eligible[:3]
        if not top or choice["player_id"] not in {p["player_id"] for p in top}:
            raise ValueError("Published baseline does not match its frozen top-three pool")
        result.append({"date": day.isoformat(), "game_id": game.game_id,
                       "start_time_utc": game.start_time_utc, "section": section,
                       "team": team, "baseline": _pick(choice), "top": _pick(top[0]),
                       "top_three": [_pick(p) for p in top]})

    for row in rows:
        g = by_game[row["game_id"]]
        add(row, g, "goal-email", "", pool.get(g.away, []) + pool.get(g.home, []))
    for card in cards:
        g = by_game[card["game_id"]]
        for row in card["goal_scorers"]:
            add(row, g, "best-card", row["team"], pool.get(row["team"], []))
    return result


def _parse_time(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("Snapshot or kickoff timestamp lacks time zone")
    return t


def _goal_outcome(box: dict[str, Any], player_id: int) -> bool | None:
    if box.get("gameState") not in {"OFF", "FINAL"}:
        return None
    stats = box.get("playerByGameStats") or {}
    for side in ("awayTeam", "homeTeam"):
        for group in ("forwards", "defense", "defensemen"):
            for skater in (stats.get(side, {}).get(group) or []):
                if str(skater.get("playerId")) == str(player_id):
                    goals = skater.get("goals")
                    return int(goals) >= 1 if goals is not None else None
    return None


def grade_shadow(artifacts: Iterable[dict[str, Any]], fetch_box: Callable[[int], dict]) -> dict:
    """Only compare paired, final, played outcomes; count exclusions separately."""
    selected = {}
    late = invalid = 0
    for artifact in artifacts:
        rows = artifact.get("goal_shadow") or []
        try:
            stamp = _parse_time(artifact["generated_at_pacific"])
        except (KeyError, ValueError, AttributeError, TypeError):
            invalid += len(rows)
            continue
        for row in rows:
            if row["date"] != artifact.get("date"):
                invalid += 1
                continue
            if stamp >= _parse_time(row["start_time_utc"]):
                late += 1
                continue
            key = (row["date"], row["game_id"], row["section"], row["team"])
            # The first pregame production snapshot is frozen before either result.
            if key not in selected or stamp < selected[key][0]:
                selected[key] = stamp, row
    cache = {}
    sections = {}
    for _, row in selected.values():
        result = sections.setdefault(row["section"], {"pairs": 0, "baseline_hits": 0, "top_hits": 0,
                                  "top_only": 0, "baseline_only": 0, "not_gradable": 0})
        game_id = row["game_id"]
        if game_id not in cache:
            try:
                cache[game_id] = fetch_box(game_id)
            except Exception:  # Unavailable boxscore is not a miss.
                cache[game_id] = {}
        baseline = _goal_outcome(cache[game_id], row["baseline"]["player_id"])
        top = _goal_outcome(cache[game_id], row["top"]["player_id"])
        if baseline is None or top is None:
            result["not_gradable"] += 1
            continue
        result["pairs"] += 1
        result["baseline_hits"] += baseline
        result["top_hits"] += top
        result["top_only"] += top and not baseline
        result["baseline_only"] += baseline and not top
    for result in sections.values():
        n = result["top_only"] + result["baseline_only"]
        # Descriptive exact paired sign test; shared games can correlate Best Card pairs.
        result["exact_paired_p"] = min(1.0, 2 * sum(comb(n, k) / (2 ** n)
                                for k in range(min(result["top_only"], result["baseline_only"]) + 1)))
    return {"sections": sections, "excluded_late": late, "excluded_invalid": invalid}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps(grade_shadow((json.loads(p.read_text()) for p in args.artifacts),
                                  lambda g: get_json(f"{WEB_API}/gamecenter/{g}/boxscore", attempts=1)),
                     indent=2, sort_keys=True))
