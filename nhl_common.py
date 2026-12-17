from __future__ import annotations

import hashlib
import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import requests

WEB_API = "https://api-web.nhle.com/v1"
STATS_API = "https://api.nhle.com/stats/rest/en"
PACIFIC = ZoneInfo("America/Los_Angeles")
START_DATE = date(2026, 9, 29)


class DataError(RuntimeError):
    pass


@dataclass(frozen=True)
class Game:
    game_id: int
    game_date: str
    start_time_utc: str
    away: str
    home: str
    game_type: int


def target_date() -> date:
    raw = os.getenv("NHL_TARGET_DATE")
    return date.fromisoformat(raw) if raw else datetime.now(PACIFIC).date()


def season_id(day: date) -> int:
    start = day.year if day.month >= 7 else day.year - 1
    return int(f"{start}{start + 1}")


def previous_season_id(day: date) -> int:
    current = str(season_id(day))
    start = int(current[:4]) - 1
    return int(f"{start}{start + 1}")


def deterministic_rng(day: date, namespace: str) -> random.Random:
    digest = hashlib.sha256(f"{day.isoformat()}|{namespace}|nhl-v1".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def get_json(url: str, *, params: dict[str, Any] | None = None, attempts: int = 4) -> Any:
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            response = requests.get(url, params=params, timeout=30)
            if response.status_code == 429 and attempt + 1 < attempts:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = max(float(retry_after), 5.0) if retry_after else min(15.0 * (attempt + 1), 45.0)
                except (TypeError, ValueError):
                    delay = min(15.0 * (attempt + 1), 45.0)
                print(f"Warning: NHL rate limit for {url}; retrying in {delay:.0f}s")
                time.sleep(delay)
                continue
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(min(2 ** attempt, 8))
    raise DataError(f"NHL request failed after {attempts} attempts: {url}: {last}") from last


def fetch_games(day: date) -> list[Game]:
    payload = get_json(f"{WEB_API}/schedule/{day.isoformat()}")
    games: list[Game] = []
    for week in payload.get("gameWeek", []):
        if week.get("date") != day.isoformat():
            continue
        for raw in week.get("games", []):
            if int(raw.get("gameType", 0)) != 2:
                continue
            away = raw.get("awayTeam", {}).get("abbrev")
            home = raw.get("homeTeam", {}).get("abbrev")
            if not away or not home or away == home:
                raise DataError(f"Invalid schedule game: {raw}")
            games.append(Game(int(raw["id"]), day.isoformat(), raw["startTimeUTC"], away, home, 2))
    ids = [g.game_id for g in games]
    if len(ids) != len(set(ids)):
        raise DataError("Duplicate NHL game IDs returned by schedule")
    return sorted(games, key=lambda g: (g.start_time_utc, g.game_id))


def fetch_standings() -> dict[str, dict[str, float]]:
    payload = get_json(f"{WEB_API}/standings/now")
    result: dict[str, dict[str, float]] = {}
    for row in payload.get("standings", []):
        team = row.get("teamAbbrev", {}).get("default")
        gp = float(row.get("gamesPlayed", 0) or 0)
        if not team:
            continue
        result[team] = {
            "gp": gp,
            "points_pct": float(row.get("pointPctg", 0) or 0),
            "goal_diff_pg": float(row.get("goalDifferential", 0) or 0) / max(gp, 1),
            "last10_pct": (2 * float(row.get("l10Wins", 0) or 0) + float(row.get("l10OtLosses", 0) or 0)) / max(2 * min(gp, 10), 1),
        }
    return result


def _stats_query(report: str, season: int) -> list[dict[str, Any]]:
    params = {
        "isAggregate": "false",
        "isGame": "false",
        "start": 0,
        "limit": 100,
        "sort": json.dumps([{"property": "playerId", "direction": "ASC"}]),
        "cayenneExp": f"seasonId={season} and gameTypeId=2",
    }
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for start in range(0, 10000, 100):
        params["start"] = start
        payload = get_json(f"{STATS_API}/{report}", params=params)
        page = payload.get("data", [])
        if not page:
            return rows
        ids = {int(row["playerId"]) for row in page if row.get("playerId")}
        # A points sort has large tied groups. Stable unique IDs avoid page
        # drift while retaining the same underlying skater statistics.
        ordered = [int(row["playerId"]) for row in page if row.get("playerId")]
        if not ordered or ordered != sorted(ids) or (seen and ordered[0] <= max(seen)):
            raise DataError(f"NHL stats pagination did not advance in player-ID order at {start}")
        seen.update(ids)
        rows.extend(page)
        total = payload.get("total")
        if len(page) < 100 or (total is not None and len(rows) >= int(total)):
            return rows
    raise DataError("NHL stats exceeded the pagination safety limit")


SKATER_TOTAL_FIELDS = ("gamesPlayed", "goals", "assists", "points", "shots")


def _club_skater_totals(season: int, team: str) -> list[dict[str, Any]]:
    payload = get_json(f"{WEB_API}/club-stats/{team}/{season}/2")
    rows = payload.get("skaters")
    if str(payload.get("season")) != str(season) or payload.get("gameType") != 2 or not rows:
        raise DataError(f"Missing or incorrect NHL club stats for {team}, {season}")
    ids: set[int] = set()
    for row in rows:
        pid = row.get("playerId")
        if type(pid) is not int or pid <= 0 or pid in ids or any(
            type(row.get(key)) is not int or row[key] < 0 for key in SKATER_TOTAL_FIELDS
        ):
            raise DataError(f"Invalid or duplicate NHL club skater for {team}, {season}: {pid}")
        ids.add(pid)
    return rows


def _skater_stats_from_clubs(season: int) -> dict[int, dict[str, Any]]:
    teams = sorted(fetch_standings())
    if len(teams) != 32:
        raise DataError(f"NHL standings listed {len(teams)} clubs, expected 32")
    totals: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for rows in pool.map(lambda team: _club_skater_totals(season, team), teams):
            for row in rows:
                pid = row["playerId"]
                total = totals.setdefault(pid, {"playerId": pid, **dict.fromkeys(SKATER_TOTAL_FIELDS, 0)})
                # Club rows cover games played for that club, including partial
                # seasons for traded skaters. Restore full-season counting totals.
                for field in SKATER_TOTAL_FIELDS:
                    total[field] += row[field]
    return totals


def fetch_skater_stats(season: int) -> dict[int, dict[str, Any]]:
    try:
        rows = _stats_query("skater/summary", season)
    except DataError as exc:
        cause = exc.__cause__
        response = cause.response if isinstance(cause, requests.HTTPError) else None
        if response is None or response.status_code != 400:
            raise
        print(f"NHL league skater summary rejected {season}; using official club totals.")
        return _skater_stats_from_clubs(season)
    return {int(r["playerId"]): r for r in rows if r.get("playerId")}


@lru_cache(maxsize=32)
def fetch_roster(team: str) -> list[dict[str, Any]]:
    payload = get_json(f"{WEB_API}/roster/{team}/current")
    players: list[dict[str, Any]] = []
    for group in ("forwards", "defensemen"):
        for row in payload.get(group, []):
            player_id = row.get("id")
            name = row.get("fullName", {}).get("default")
            if not name:
                first = row.get("firstName", {}).get("default", "").strip()
                last = row.get("lastName", {}).get("default", "").strip()
                name = " ".join(part for part in (first, last) if part)
            if player_id and name:
                players.append({"player_id": int(player_id), "name": name, "position": row.get("positionCode", "")})
    return players



def fetch_game_active_player_ids(game_id: int) -> set[int]:
    """Return skater IDs confirmed on the NHL gamecenter roster/boxscore.

    Active-roster verification is protective but non-critical. If the NHL
    gamecenter endpoint is unavailable or rate-limited, return an empty set so
    the caller can try a recent official lineup instead of treating an
    unavailable response as evidence of active players.
    """
    url = f"{WEB_API}/gamecenter/{game_id}/boxscore"
    try:
        payload = get_json(url, attempts=3)
    except DataError as exc:
        print(f"Warning: active-player verification unavailable for game {game_id}: {exc}")
        return set()

    stats = payload.get("playerByGameStats", {}) or {}
    active: set[int] = set()
    for side in ("awayTeam", "homeTeam"):
        side_stats = stats.get(side, {}) or {}
        for group in ("forwards", "defense", "defensemen"):
            for row in side_stats.get(group, []) or []:
                player_id = row.get("playerId")
                if player_id:
                    active.add(int(player_id))
    return active

def blend_player(current: dict[str, Any] | None, prior: dict[str, Any] | None) -> dict[str, float]:
    current = current or {}
    prior = prior or {}
    cgp = float(current.get("gamesPlayed", 0) or 0)
    pgp = float(prior.get("gamesPlayed", 0) or 0)
    current_weight = min(cgp / 20.0, 0.75)
    prior_weight = 1.0 - current_weight

    def rate(key: str, row: dict[str, Any], gp: float) -> float:
        return float(row.get(key, 0) or 0) / max(gp, 1)

    return {
        "gp": cgp,
        "goal_rate": current_weight * rate("goals", current, cgp) + prior_weight * rate("goals", prior, pgp),
        "assist_rate": current_weight * rate("assists", current, cgp) + prior_weight * rate("assists", prior, pgp),
        "shot_rate": current_weight * rate("shots", current, cgp) + prior_weight * rate("shots", prior, pgp),
        "points_rate": current_weight * rate("points", current, cgp) + prior_weight * rate("points", prior, pgp),
        "sample_gp": cgp + min(pgp, 82) * prior_weight,
    }


def confidence(score: float, *, high: float, medium: float) -> str:
    if score >= high:
        return "HIGH"
    if score >= medium:
        return "MEDIUM"
    return "LOW"


def chunked(values: Iterable[Any], size: int) -> Iterable[list[Any]]:
    batch: list[Any] = []
    for value in values:
        batch.append(value)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def fetch_recent_active_skater_ids(team: str, day: date) -> set[int]:
    """Conservative pregame eligibility: skaters dressed in team's last completed game.

    This is not a confirmed lineup for today's game. Missing or unavailable data
    returns an empty set so callers can fail closed rather than select injured players.
    """
    payload = get_json(f"{WEB_API}/club-schedule-season/{team}/{season_id(day)}")
    prior_games = [g for g in payload.get("games", [])
                   if g.get("gameDate", "") < day.isoformat()
                   and int(g.get("gameType", 0)) == 2
                   and g.get("gameState") in ("OFF", "FINAL")]
    if not prior_games:
        return set()
    latest = max(prior_games, key=lambda g: (g["gameDate"], int(g["id"])))
    box = get_json(f"{WEB_API}/gamecenter/{latest['id']}/boxscore")
    ids = set()
    for side in ("awayTeam", "homeTeam"):
        for group in ("forwards", "defense", "defensemen"):
            for player in (box.get("playerByGameStats", {}).get(side, {}).get(group, []) or []):
                if player.get("playerId"):
                    ids.add(int(player["playerId"]))
    roster_ids = {p["player_id"] for p in fetch_roster(team)}
    return ids & roster_ids
