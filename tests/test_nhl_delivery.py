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


def test_recap_is_bounded_and_skips_close_to_puck(monkeypatch):
    from datetime import timedelta
    import subprocess
    now = datetime(2026, 12, 4, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(daily, "utc_now", lambda: now)
    seen = []

    def timeout(cmd, *, check, timeout):
        seen.append((cmd, check, timeout))
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(daily.subprocess, "run", timeout)
    daily.prepare_recap(now + timedelta(minutes=4, seconds=59))
    assert not seen
    daily.prepare_recap(now + timedelta(minutes=5))
    assert seen == [([daily.sys.executable, "-m", "nhl_results_tracker", "--recap-only"], True, 45)]


def test_publish_follows_recap_without_changing_idempotency(tmp_path, monkeypatch):
    now = datetime(2026, 12, 4, 18, tzinfo=timezone.utc)
    monkeypatch.chdir(tmp_path)
    calls = []
    book = object()
    for name, stub in {
        "target_date": lambda: DAY,
        "utc_now": lambda: now,
        "fetch_games": lambda _: [GAME],
        "publication_book": lambda: book,
        "existing_publication": lambda *_: False,
        "fetch_standings": lambda: {},
        "fetch_skater_stats": lambda _: {},
        "build_player_pool": lambda *_: [],
        "evaluate_games": lambda *_: [1],
        "goal_scorer_email": lambda *_: [1],
        "best_cards": lambda *_: [1],
        "goal_shadow": lambda *_args, **_kwargs: {},
        "prepare_recap": lambda _: calls.append("recap"),
        "publish_slate": lambda *_: calls.append("publish") or True,
    }.items():
        monkeypatch.setattr(daily, name, stub)
    monkeypatch.setattr("nhl_availability.apply_availability", lambda *_args, **_kwargs: ([], {}))
    assert daily.run()["status"] == "published"
    assert calls == ["recap", "publish"]
    monkeypatch.setattr(daily, "existing_publication", lambda *_: True)
    assert daily.run()["status"] == "already-published"
    assert calls == ["recap", "publish"]


@pytest.mark.parametrize("verify", [True, False])
def test_recap_only_writes_verified_summary_not_historical_grades(monkeypatch, verify):
    import nhl_results_tracker as tracker

    now = datetime(2026, 12, 5, 18, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    class History:
        title = tracker.HISTORY_TAB

        def get_all_values(self):
            rows = []
            for i, pick in enumerate(["Game Winner", "Goal Scorer", "Goal Scorer",
                                      "Player Assist", "Player Assist", "Shots on Goal", "Shots on Goal"]):
                rows.append([DAY.isoformat(), "1", "123", "BUF at EDM", pick,
                             "EDM" if i == 0 else f"Skater {i}", "EDM", "", "", "Pending", "", "", "", ""])
            return [tracker.HEADERS] + rows

        def batch_update(self, *args, **kwargs):
            pytest.fail("morning recap must not change history")

    class Identities:
        title = tracker.IDENTITY_TAB

        def get_all_values(self):
            picks = ["Goal Scorer", "Goal Scorer", "Player Assist", "Player Assist", "Shots on Goal", "Shots on Goal"]
            return [tracker.IDENTITY_HEADERS] + [[DAY.isoformat(), "1", "123", pick, f"Skater {i}", "EDM", str(i)]
                                                 for i, pick in enumerate(picks, start=1)]

    class Summary:
        id = 99

        def get_all_values(self):
            return []

        def get_values(self, _):
            return []

    class Book:
        requests = []

        def worksheet(self, name):
            return {tracker.HISTORY_TAB: History(), tracker.IDENTITY_TAB: Identities(),
                    tracker.SUMMARY_TAB: Summary()}[name]

        def batch_update(self, obj):
            self.requests = obj["requests"]

        def open_by_key(self, _):
            return self

    book = Book()
    def player(i):
        stats = {"goals": int(i == 1), "assists": int(i == 3), "sog": 2, "toi": "10:00", "playerId": i}
        if i == 6 and not verify:
            del stats["sog"]
        return stats
    raw = {"gameState": "OFF", "awayTeam": {"abbrev": "BUF", "score": 1},
           "homeTeam": {"abbrev": "EDM", "score": 2},
           "playerByGameStats": {"homeTeam": {"forwards": [player(i) for i in range(1, 7)]}}}
    monkeypatch.setenv("NHL_SPREADSHEET_ID", "test")
    monkeypatch.setattr(tracker, "datetime", Clock)
    monkeypatch.setattr(tracker, "_client", lambda: book)
    monkeypatch.setattr(tracker, "get_json", lambda *_args, **_kwargs: raw)
    result = tracker.run(recap_only=True)
    assert result["summary_rows"] == (7 if verify else 0)
    assert len(book.requests) == int(verify)
    if verify:
        rows = book.requests[0]["updateCells"]["rows"]
        assert len(rows) == 8
        assert all(row["values"][0]["userEnteredValue"]["stringValue"] == DAY.isoformat()
                   for row in rows[1:])
