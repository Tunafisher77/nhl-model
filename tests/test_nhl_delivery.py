from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from nhl_common import Game
from nhl_results_tracker import Box, _grade, _read_box
from nhl_slate import delivery_deadline
import nhl_publish
import run_daily_nhl as daily


DAY = date(2026, 12, 4)
GAME = Game(2026020441, DAY.isoformat(), "2026-12-05T00:00:00Z", "BUF", "EDM", 2)


def test_off_day_is_quiet_and_not_published(tmp_path, monkeypatch):
    monkeypatch.setenv("NHL_RUN_MANIFEST", str(tmp_path / "status.json"))
    monkeypatch.setattr(daily, "target_date", lambda: DAY)
    monkeypatch.setattr(daily, "utc_now", lambda: datetime(2026, 12, 4, 18, tzinfo=timezone.utc))
    monkeypatch.setattr(daily, "fetch_games", lambda _: [])
    monkeypatch.setattr(daily, "publication_book", lambda: pytest.fail("touched Sheets on an off day"))
    assert daily.run()["status"] == "no-games"
    assert "no-games" in (tmp_path / "status.json").read_text()


def test_pregame_deadline_prevents_any_publication(tmp_path, monkeypatch):
    monkeypatch.setenv("NHL_RUN_MANIFEST", str(tmp_path / "status.json"))
    monkeypatch.setattr(daily, "target_date", lambda: DAY)
    monkeypatch.setattr(daily, "utc_now", lambda: datetime(2026, 12, 4, 23, 51, tzinfo=timezone.utc))
    monkeypatch.setattr(daily, "fetch_games", lambda _: [GAME])
    monkeypatch.setattr(daily, "publication_book", lambda: pytest.fail("touched Sheets too late"))
    assert daily.run()["status"] == "past-pregame-cutoff"
    assert delivery_deadline([GAME]).minute == 50


def test_identity_grades_abbreviated_name_and_unknown_is_not_dnp():
    box = Box("OFF", "BUF 2 - EDM 3",
              {42: {"playerId": 42, "name": {"default":"D. Pastrnak"}, "goals": 1}}, {}, True)
    row = {"Pick Type": "Goal Scorer", "Selection": "David Pastrnak", "Team": "BOS"}
    assert _grade(row, box, 42) == ("1", "HIT")
    assert _grade(row, box) == ("", "UNVERIFIED")
    assert _grade(row, box, 99) == ("DNP", "DNP")
    box.complete = False
    assert _grade(row, box, 99) == ("", "UNVERIFIED")


def test_missing_stat_is_unverified_not_a_miss():
    box = Box("OFF", "BUF 2 - EDM 3", {42: {"playerId": 42, "toi": "12:00"}}, {}, True)
    row = {"Pick Type": "Shots on Goal", "Selection": "Skater", "Team": "BUF"}
    assert _grade(row, box, 42) == ("", "UNVERIFIED")


def test_empty_player_payload_does_not_prove_dnp():
    box = _read_box({"gameState":"FINAL","awayTeam":{"abbrev":"BUF","score":2},"homeTeam":{"abbrev":"EDM","score":3}})
    assert not box.complete
    assert _grade({"Pick Type":"Game Winner","Selection":"EDM"},box) == ("EDM","HIT")


def test_atomic_publication_has_all_three_tables_and_marker(monkeypatch):
    class Sheet:
        def __init__(self, i, title):
            self.id, self.title = i, title
        def get_values(self, _):
            return []
        def get_all_values(self):
            return []
    sheets = {}
    def get(_, name, **kwargs):
        return sheets.setdefault(name, Sheet(len(sheets), name))
    monkeypatch.setattr(nhl_publish, "_sheet", get)
    monkeypatch.setattr(nhl_publish, "existing_publication", lambda *_: None)
    monkeypatch.setattr(nhl_publish, "stage_rows", lambda *_: ([[DAY.isoformat()]], [[DAY.isoformat()]], [[DAY.isoformat()]]*7, [[DAY.isoformat()]]*6))
    class Book:
        def batch_update(self, values):
            self.values = values
    book = Book()
    puck = datetime(2026, 12, 5, 0, tzinfo=timezone.utc)
    deadline = delivery_deadline([GAME])
    good = datetime(2026, 12, 4, 19, tzinfo=timezone.utc)
    assert nhl_publish.publish_slate(book, DAY, [], [], [{}], puck, deadline, clock=lambda: good)
    req = book.values["requests"]
    assert [next(iter(x)) for x in req] == ["updateCells"]*3 + ["appendCells"]*3
    assert req[-1]["appendCells"]["sheetId"] == sheets[nhl_publish.META_TAB].id
    late = Book()
    with pytest.raises(TimeoutError):
        nhl_publish.publish_slate(late, DAY, [], [], [{}], puck, deadline, clock=lambda: deadline)
    assert not hasattr(late, "values")


def test_just_created_sheet_blank_row_is_not_a_schema_mismatch():
    class Sheet:
        title = "New NHL log"
        def get_all_values(self):
            return [["", "", " "]]
    assert nhl_publish._checked_values(Sheet(), nhl_publish.META_HEADERS) == []
