from __future__ import annotations

import argparse
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import gspread

from nhl_common import PACIFIC, WEB_API, fetch_roster, get_json
from nhl_publish import (
    HISTORY_HEADERS as HEADERS, IDENTITY_HEADERS, IDENTITY_TAB,
    _checked_values, _client, _replace, _sheet,
)

HISTORY_TAB = "NHL Best Card Results"
SUMMARY_TAB = "NHL Best Card Results Email Summary"
SUMMARY_HEADERS = ["Result Date", "Card", "Matchup", "Final Score", "Pick Type", "Selection", "Actual", "Result", "Status"]
FINAL = {"OFF", "FINAL"}
RETRYABLE = {"", "Pending", "UNVERIFIED", "DNP"}
# Confirmed late publication from GitHub run 46830422212. Preserve the rows,
# but don't include them in new metrics or recap selections.
KNOWN_LATE = {"2026-12-01"}


@dataclass
class Box:
    state: str
    score: str
    by_id: dict[int, dict[str, Any]]
    by_name: dict[tuple[str, str], list[dict[str, Any]]]
    complete: bool


def normalize(name: str) -> str:
    stripped = unicodedata.normalize("NFKD", name.casefold())
    return "".join(c for c in stripped if c.isalnum())


def _records(values: list[list[str]]) -> list[dict[str, str]]:
    if not values:
        return []
    return [{h: row[i] if i < len(row) else "" for i, h in enumerate(values[0])}
            for row in values[1:]]


def _read_box(raw: dict[str, Any], roster_names=None) -> Box:
    lookup = roster_names or {}
    by_id = {}
    by_name = {}
    state = str(raw.get("gameState", ""))
    stats = raw.get("playerByGameStats", {}) or {}
    teams = [raw.get(f"{side}Team", {}) for side in ("away", "home")]
    scores = [t.get("score") for t in teams]
    score = ""
    if state in FINAL and all(isinstance(s, int) for s in scores) and scores[0] != scores[1]:
        score = f"{teams[0]['abbrev']} {scores[0]} - {teams[1]['abbrev']} {scores[1]}"
    counts = []
    for side, team in zip(("awayTeam", "homeTeam"), teams):
        side_stats = stats.get(side, {}) or {}
        distinct = set()
        for group in ("forwards", "defense", "defensemen"):
            for player in side_stats.get(group, []) or []:
                if not player.get("playerId"):
                    continue
                pid = int(player["playerId"])
                distinct.add(pid)
                by_id[pid] = player
                names = [player.get("name", {}).get("default", ""), lookup.get(pid, "")]
                for name in set(normalize(n) for n in names if n):
                    bucket = by_name.setdefault((team.get("abbrev", ""), name), [])
                    if all(p.get("playerId") != player.get("playerId") for p in bucket):
                        bucket.append(player)
        counts.append(len(distinct))
    # Do not interpret missing IDs as scratches on a partial or malformed feed.
    return Box(state, score, by_id, by_name, bool(score and min(counts) >= 12))


def _grade(row, box: Box, player_id: int | None = None):
    if box.state not in FINAL or not box.score:
        return "", "Pending"
    pick_type = row["Pick Type"]
    selection = row["Selection"]
    if pick_type == "Game Winner":
        parts = box.score.split()
        winner = parts[0] if int(parts[1]) > int(parts[4]) else parts[3]
        return winner, "HIT" if selection == winner else "MISS"
    field = {"Goal Scorer": "goals", "Player Assist": "assists", "Shots on Goal": "sog"}.get(pick_type)
    if not field:
        return "", "UNSUPPORTED"
    if player_id:
        player = box.by_id.get(player_id)
    else:
        matches = box.by_name.get((row.get("Team", ""), normalize(selection)), [])
        player = matches[0] if len(matches) == 1 else None
    if player is None:
        if player_id and box.complete:
            return "DNP", "DNP"
        return "", "UNVERIFIED"
    if field not in player or player[field] is None:
        return "", "UNVERIFIED"
    actual = int(player[field])
    if actual == 0 and re.fullmatch(r"0{1,2}:00", str(player.get("toi", ""))):
        return ("DNP", "DNP") if box.complete else ("", "UNVERIFIED")
    return str(actual), "HIT" if actual >= 1 else "MISS"


def _id_key(r):
    return tuple(r.get(k, "") for k in IDENTITY_HEADERS[:-1])


def recap_is_complete(rows):
    if not rows or any(r[7] not in {"HIT", "MISS", "DNP"} or r[8] != "Final" or not r[3] for r in rows):
        return False
    counts = Counter((r[1], r[2]) for r in rows)
    distinct_picks = {(r[1], r[2], r[4], r[5]) for r in rows}
    return all(n == 7 for n in counts.values()) and len(distinct_picks) == len(rows)


def run(*, recap_only=False) -> dict[str, int]:
    """The morning path only prepares the recap; the scheduled job owns history."""
    book = _client().open_by_key(os.environ["NHL_SPREADSHEET_ID"])
    if recap_only:
        try:
            history = book.worksheet(HISTORY_TAB)
        except gspread.WorksheetNotFound:
            return {"graded": 0, "summary_rows": 0}
    else:
        history = _sheet(book, HISTORY_TAB, rows=5000, cols=len(HEADERS))
    values = _checked_values(history, HEADERS)
    if not values:
        return {"graded": 0, "summary_rows": 0}
    try:
        ids = _records(_checked_values(book.worksheet(IDENTITY_TAB), IDENTITY_HEADERS))
    except gspread.WorksheetNotFound:
        ids = []
    pid_map = {_id_key(r): int(r["NHL Player ID"]) for r in ids if r.get("NHL Player ID", "").isdigit()}
    records = _records(values)
    today = datetime.now(PACIFIC).date()
    oldest = (today - timedelta(days=10)).isoformat()
    result_date = (today - timedelta(days=1)).isoformat()
    eligible = [(i, row) for i, row in enumerate(records, start=2)
                if oldest <= row.get("Run Date", "") < today.isoformat()
                and (not recap_only or row["Run Date"] == result_date)
                and row["Run Date"] not in KNOWN_LATE
                and row.get("Result") in RETRYABLE]
    ids_needing_names = {r["Game ID"] for _, r in eligible if r["Pick Type"] != "Game Winner" and
                         not pid_map.get(_id_key(r))}
    cached = {}
    updates = []
    graded = 0
    for index, row in eligible:
        game_id = row.get("Game ID")
        if not game_id:
            continue
        if game_id not in cached:
            try:
                raw = get_json(f"{WEB_API}/gamecenter/{game_id}/boxscore", attempts=2)
                names = {}
                if game_id in ids_needing_names and raw.get("gameState") in FINAL:
                    for side in ("awayTeam", "homeTeam"):
                        team = raw.get(side, {}).get("abbrev")
                        if team:
                            try:
                                names.update((r["player_id"], r["name"]) for r in fetch_roster(team))
                            except Exception as exc:
                                print(f"Legacy name resolution unavailable for {team}: {exc}")
                cached[game_id] = _read_box(raw, names)
            except Exception as exc:
                print(f"Deferring grading for {game_id}: {exc}")
                cached[game_id] = Box("", "", {}, {}, False)
        box = cached[game_id]
        actual, result = _grade(row, box, pid_map.get(_id_key(row)))
        if result == "Pending" or (row.get("Result") == "DNP" and result == "UNVERIFIED"):
            continue
        if (row.get("Actual"), row.get("Result")) == (actual, result) and row.get("Game Status") == "Final":
            continue
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        updates.append({"range": f"J{index}:N{index}", "values": [["Final", box.score, actual, result, stamp]]})
        row.update({"Game Status": "Final", "Final Score": box.score, "Actual": actual, "Result": result})
        graded += result in {"HIT", "MISS", "DNP"}
    if updates and not recap_only:
        history.batch_update(updates, value_input_option="RAW")

    output = [[result_date, r["Card"], r["Matchup"], r["Final Score"], r["Pick Type"],
               r["Selection"], r["Actual"], r["Result"], r["Game Status"]]
              for r in records if r.get("Run Date") == result_date and result_date not in KNOWN_LATE]
    # The two paths may run at the same time. Neither overwrites a recap
    # with partial Pending/UNVERIFIED rows, which could race a verified one.
    if not recap_is_complete(output):
        return {"graded": graded, "summary_rows": 0}
    summary = _sheet(book, SUMMARY_TAB, rows=100, cols=len(SUMMARY_HEADERS))
    if summary.get_all_values() != [SUMMARY_HEADERS] + output:
        book.batch_update({"requests": [_replace(summary, SUMMARY_HEADERS, output)]})
    return {"graded": graded, "summary_rows": len(output)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--recap-only", action="store_true",
                        help="Verify yesterday's summary without updating historical grades")
    print(run(recap_only=parser.parse_args().recap_only))
