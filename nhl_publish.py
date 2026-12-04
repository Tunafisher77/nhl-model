from __future__ import annotations

import os
from datetime import date
from typing import Any

import gspread
import google.auth
from google.oauth2.service_account import Credentials


SCOPES = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]


def _client() -> gspread.Client:
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw:
        import json
        credentials = Credentials.from_service_account_info(json.loads(raw), scopes=SCOPES)
    else:
        credentials, _ = google.auth.default(scopes=SCOPES)
    return gspread.authorize(credentials)


def _sheet(book: gspread.Spreadsheet, title: str, rows: int = 200, cols: int = 20) -> gspread.Worksheet:
    try:
        return book.worksheet(title)
    except gspread.WorksheetNotFound:
        return book.add_worksheet(title, rows=rows, cols=cols)


def replace_rows(title: str, headers: list[str], rows: list[list[Any]]) -> None:
    book = _client().open_by_key(os.environ["NHL_SPREADSHEET_ID"])
    sheet = _sheet(book, title, rows=max(100, len(rows) + 20), cols=max(12, len(headers)))
    sheet.clear()
    values = [headers] + rows
    sheet.update(values=values, range_name=f"A1:{gspread.utils.rowcol_to_a1(len(values), len(headers))}")


def append_unique_rows(title: str, headers: list[str], rows: list[list[Any]], key_columns: int) -> None:
    book = _client().open_by_key(os.environ["NHL_SPREADSHEET_ID"])
    sheet = _sheet(book, title, rows=max(1000, len(rows) + 20), cols=max(12, len(headers)))
    existing = [row for row in sheet.get_all_values() if any(str(v).strip() for v in row)]
    if existing:
        while existing[0] and not str(existing[0][-1]).strip():
            existing[0].pop()
    if existing and existing[0] != headers:
        raise RuntimeError(f"Refusing to write {title}: header schema mismatch")
    if not existing:
        sheet.update(values=[headers], range_name=f"A1:{gspread.utils.rowcol_to_a1(1, len(headers))}")
        existing = [headers]
    keys = {tuple(row[:key_columns]) for row in existing[1:]}
    new_rows = [row for row in rows if tuple(str(v) for v in row[:key_columns]) not in keys]
    if new_rows:
        sheet.append_rows(new_rows, value_input_option="USER_ENTERED")


def publish_game_email(day: date, rows: list[dict[str, Any]]) -> None:
    headers = ["Run Date", "Game ID", "Start UTC", "Matchup", "Pick", "Win Probability", "Confidence", "Reason"]
    values = [[day.isoformat(), r["game_id"], r["start_time_utc"], f'{r["away"]} at {r["home"]}', r["pick"],
               r["win_probability"], r["confidence"], r["reason"]] for r in rows]
    replace_rows("NHL Game Email Summary", headers, values)


def publish_goal_email(day: date, rows: list[dict[str, Any]]) -> None:
    headers = ["Run Date", "Game ID", "Matchup", "Player", "Team", "Goal Score", "Goal Rate", "Shots/Game", "Confidence"]
    values = [[day.isoformat(), r["game_id"], r["matchup"], r["name"], r["team"], r["goal_score"],
               round(r["goal_rate"], 3), round(r["shot_rate"], 2), r["confidence"]] for r in rows]
    replace_rows("NHL Goal Scorer Email Summary", headers, values)


def publish_best_cards(day: date, cards: list[dict[str, Any]]) -> None:
    headers = ["Run Date", "Card", "Game ID", "Matchup", "Pick Type", "Selection", "Team", "Model Score", "Confidence"]
    values: list[list[Any]] = []
    for card in cards:
        base = [day.isoformat(), card["card"], card["game_id"], card["matchup"]]
        values.append(base + ["Game Winner", card["game_pick"], card["game_pick"], "", card["game_confidence"]])
        for p in card["goal_scorers"]:
            values.append(base + ["Goal Scorer", p["name"], p["team"], p["goal_score"], confidence_label(p["goal_score"], 32, 23)])
        for p in card["assists"]:
            values.append(base + ["Player Assist", p["name"], p["team"], p["assist_score"], confidence_label(p["assist_score"], 40, 28)])
        for p in card["shots"]:
            values.append(base + ["Shots on Goal", p["name"], p["team"], p["shot_score"], confidence_label(p["shot_score"], 80, 60)])
    history_headers = headers + ["Game Status", "Final Score", "Actual", "Result", "Graded At UTC"]
    history_values = [row + ["Pending", "", "", "", ""] for row in values]
    append_unique_rows("NHL Best Card Results", history_headers, history_values, key_columns=6)
    replace_rows("NHL Best Card Email Summary", headers, values)


def confidence_label(score: float, high: float, medium: float) -> str:
    return "HIGH" if score >= high else "MEDIUM" if score >= medium else "LOW"


META_TAB = "NHL Slate Publication Log"
IDENTITY_TAB = "NHL Pick Identities"
META_HEADERS = ["Run Date", "Published UTC", "First Puck UTC", "Send Before UTC",
                "Game Picks", "Goal Scorers", "Best Cards"]
IDENTITY_HEADERS = ["Run Date", "Card", "Game ID", "Pick Type", "Selection", "Team", "NHL Player ID"]
GAME_HEADERS = ["Run Date", "Game ID", "Start UTC", "Matchup", "Pick", "Win Probability", "Confidence", "Reason"]
GOAL_HEADERS = ["Run Date", "Game ID", "Matchup", "Player", "Team", "Goal Score", "Goal Rate", "Shots/Game", "Confidence"]
CARD_HEADERS = ["Run Date", "Card", "Game ID", "Matchup", "Pick Type", "Selection", "Team", "Model Score", "Confidence"]
HISTORY_HEADERS = CARD_HEADERS + ["Game Status", "Final Score", "Actual", "Result", "Graded At UTC"]


def publication_book():
    return _client().open_by_key(os.environ["NHL_SPREADSHEET_ID"])


def _checked_values(sheet, headers, *, columns=None):
    # Sheets may represent a just-created tab as a single all-blank row.
    # Keep internal blank rows (their worksheet row numbers matter to grading).
    rows = list(sheet.get_values(columns) if columns else sheet.get_all_values())
    while rows and not any(str(value).strip() for value in rows[-1]):
        rows.pop()
    if rows and rows[0][:len(headers)] != headers:
        raise RuntimeError(f"Unexpected header for {sheet.title}; did not overwrite historical data")
    return rows


def existing_publication(book, day: date, *, verify_summaries=False):
    try:
        meta = book.worksheet(META_TAB)
    except gspread.WorksheetNotFound:
        return None
    rows = _checked_values(meta, META_HEADERS)
    matches = [r for r in rows[1:] if len(r) == len(META_HEADERS) and r[0] == day.isoformat()]
    if len(matches) > 1:
        raise RuntimeError(f"Duplicate NHL publication markers for {day}")
    if not matches:
        return None
    mark = matches[0]
    if verify_summaries:
        expected = [int(mark[4]), int(mark[5]), 7 * int(mark[6])]
        names = ["NHL Game Email Summary", "NHL Goal Scorer Email Summary", "NHL Best Card Email Summary"]
        for name, count in zip(names, expected):
            dates = book.worksheet(name).get_values("A2:A")
            if len(dates) != count or not all(r and r[0] == mark[0] for r in dates):
                raise RuntimeError(f"{name} is not complete for {day}; expected {count} fresh rows")
    return mark


def _cells(rows):
    def value(v):
        if isinstance(v, (int, float)):
            return {"numberValue": v}
        return {"stringValue": str(v)}
    return [{"values": [{"userEnteredValue": value(v)} for v in row]} for row in rows]


def _append(sheet, existing, header, rows):
    return {"appendCells": {"sheetId": sheet.id, "fields": "userEnteredValue",
                             "rows": _cells(([] if existing else [header]) + rows)}}


def _replace(sheet, header, rows):
    # Include the old tail, clearing only the owned columns so prior dates
    # cannot survive a small slate. The entire group is committed together.
    height = max(len(sheet.get_values("A:A")), len(rows) + 1)
    return {"updateCells": {"range": {"sheetId": sheet.id, "startRowIndex": 0,
                "endRowIndex": height, "startColumnIndex": 0, "endColumnIndex": len(header)},
                "rows": _cells([header] + rows), "fields": "userEnteredValue"}}


def stage_rows(day, game_rows, goal_rows, cards):
    ds = day.isoformat()
    games = [[ds, r["game_id"], r["start_time_utc"], f'{r["away"]} at {r["home"]}', r["pick"],
              r["win_probability"], r["confidence"], r["reason"]] for r in game_rows]
    goals = [[ds, r["game_id"], r["matchup"], r["name"], r["team"], r["goal_score"],
              round(r["goal_rate"], 3), round(r["shot_rate"], 2), r["confidence"]] for r in goal_rows]
    picks, ids = [], []
    for card in cards:
        base = [ds, card["card"], card["game_id"], card["matchup"]]
        picks.append(base + ["Game Winner", card["game_pick"], card["game_pick"], "", card["game_confidence"]])
        for section, label, score, high, medium in [
            ("goal_scorers", "Goal Scorer", "goal_score", 32, 23),
            ("assists", "Player Assist", "assist_score", 40, 28),
            ("shots", "Shots on Goal", "shot_score", 80, 60),
        ]:
            if len(card[section]) != 2:
                raise RuntimeError(f"Expected exactly two {label} picks")
            for p in card[section]:
                picks.append(base + [label, p["name"], p["team"], p[score], confidence_label(p[score], high, medium)])
                ids.append(base[:3] + [label, p["name"], p["team"], p["player_id"]])
    return games, goals, picks, ids


def publish_slate(book, day, game_rows, goal_rows, cards, first_puck, deadline, *, clock=None):
    from nhl_slate import utc_now
    clock = clock or utc_now
    if existing_publication(book, day):
        return False
    games, goals, picks, ids = stage_rows(day, game_rows, goal_rows, cards)
    summaries = [
        ("NHL Game Email Summary", GAME_HEADERS, games),
        ("NHL Goal Scorer Email Summary", GOAL_HEADERS, goals),
        ("NHL Best Card Email Summary", CARD_HEADERS, picks),
    ]
    requests = [_replace(_sheet(book, name, rows=300), headers, rows) for name, headers, rows in summaries]
    history = _sheet(book, "NHL Best Card Results", rows=5000, cols=len(HISTORY_HEADERS))
    identity = _sheet(book, IDENTITY_TAB, rows=5000, cols=len(IDENTITY_HEADERS))
    meta = _sheet(book, META_TAB, rows=500, cols=len(META_HEADERS))
    existing_history = _checked_values(history, HISTORY_HEADERS)
    existing_ids = _checked_values(identity, IDENTITY_HEADERS)
    existing_meta = _checked_values(meta, META_HEADERS)
    if any(r and r[0] == day.isoformat() for r in existing_meta[1:]):
        return False
    history_keys = {tuple(r[:6]) for r in existing_history[1:]}
    batch_history = [r + ["Pending", "", "", "", ""] for r in picks if tuple(map(str, r[:6])) not in history_keys]
    identity_keys = {tuple(r[:6]) for r in existing_ids[1:]}
    batch_ids = [r for r in ids if tuple(map(str, r[:6])) not in identity_keys]
    for sheet, old_rows, header, batch in (
        (history, existing_history, HISTORY_HEADERS, batch_history),
        (identity, existing_ids, IDENTITY_HEADERS, batch_ids),
    ):
        if batch or not old_rows:
            requests.append(_append(sheet, old_rows, header, batch))
    published = clock()
    if published >= deadline:
        raise TimeoutError("Prep ran past the pregame deadline; nothing published")
    requests.append(_append(meta, existing_meta, META_HEADERS, [[day.isoformat(), published.isoformat(),
                    first_puck.isoformat(), deadline.isoformat(), len(games), len(goals), len(cards)]]))
    book.batch_update({"requests": requests})
    return True
