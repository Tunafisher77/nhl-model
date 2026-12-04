from datetime import date

from nhl_common import Game
from nhl_goal_backtest import goal_shadow, grade_shadow


DAY = date(2026, 12, 3)
GAME = Game(42, DAY.isoformat(), "2026-12-04T00:00:00Z", "BOS", "TOR", 2)
TOP = dict(player_id=1, name="Top", goal_score=60, team="BOS")
TIE = dict(player_id=3, name="Tie", goal_score=60, team="TOR")
BASE = dict(player_id=2, name="Base", goal_score=50, team="TOR")
ROWS = goal_shadow([dict(BASE, game_id=42)], [GAME], {"TOR": [TIE, BASE], "BOS": [TOP]}, DAY)


def artifact(time, rows=ROWS):
    return {"date": DAY.isoformat(), "generated_at_pacific": time, "goal_shadow": rows}


def test_shadow_preserves_real_pick_and_breaks_tie_by_player_id():
    assert ROWS[0]["baseline"] == BASE
    assert ROWS[0]["top"] == TOP
    assert ROWS[0]["top_three"] == [TOP, TIE, BASE]


def test_late_and_duplicate_snapshots_cannot_inflate_results():
    def box(game):
        assert game == 42
        return {"gameState": "OFF", "playerByGameStats": {"awayTeam": {
            "forwards": [{"playerId": 1, "goals": 1}, {"playerId": 2, "goals": 0}]}}}

    result = grade_shadow([artifact("2026-12-03T19:00:00-08:00"),
                          artifact("2026-12-03T06:00:00-08:00"),
                          artifact("2026-12-03T07:00:00-08:00")], box)
    assert result["excluded_late"] == 1
    assert result["sections"]["goal-email"]["pairs"] == 1
    assert result["sections"]["goal-email"]["top_only"] == 1


def test_absent_skater_is_ungradable_not_a_miss():
    result = grade_shadow([artifact("2026-12-03T06:00:00-08:00")],
                          lambda _: {"gameState": "OFF", "playerByGameStats": {
                              "awayTeam": {"forwards": [{"playerId": 1, "goals": 1}]}}})
    assert result["sections"]["goal-email"]["not_gradable"] == 1
    assert result["sections"]["goal-email"]["pairs"] == 0
