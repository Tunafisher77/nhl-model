from datetime import date

from nhl_common import blend_player, previous_season_id, season_id


def test_season_ids():
    assert season_id(date(2026, 9, 29)) == 20262027
    assert previous_season_id(date(2026, 9, 29)) == 20252026


def test_prior_stats_power_early_season():
    row = blend_player({"gamesPlayed": 0}, {"gamesPlayed": 82, "goals": 41, "assists": 50, "shots": 246, "points": 91})
    assert row["goal_rate"] == .5
    assert row["shot_rate"] == 3


def test_current_season_weight_is_capped():
    row = blend_player({"gamesPlayed": 40, "goals": 40, "assists": 0, "shots": 160, "points": 40},
                       {"gamesPlayed": 80, "goals": 0, "assists": 40, "shots": 160, "points": 40})
    assert round(row["goal_rate"], 3) == .75


def test_nhl_roster_name_shape_is_documented():
    row = {"firstName": {"default": "Connor"}, "lastName": {"default": "McDavid"}}
    name = " ".join(part for part in (
        row.get("firstName", {}).get("default", "").strip(),
        row.get("lastName", {}).get("default", "").strip(),
    ) if part)
    assert name == "Connor McDavid"


def test_recent_game_verification_excludes_rostered_nonparticipants(monkeypatch):
    import nhl_common
    def fake_get(url):
        if "club-schedule-season" in url:
            return {"games": [{"id": 101, "gameDate": "2026-11-03", "gameType": 2, "gameState": "OFF"}]}
        return {"playerByGameStats": {"homeTeam": {"forwards": [{"playerId": 2}]}, "awayTeam": {}}}
    monkeypatch.setattr(nhl_common, "get_json", fake_get)
    monkeypatch.setattr(nhl_common, "fetch_roster", lambda team: [
        {"player_id": 1}, {"player_id": 2}])
    assert nhl_common.fetch_recent_active_skater_ids("LAK", date(2026, 11, 4)) == {2}


def test_recent_game_verification_fails_closed_without_completed_game(monkeypatch):
    import nhl_common
    monkeypatch.setattr(nhl_common, "get_json", lambda url: {"games": []})
    assert nhl_common.fetch_recent_active_skater_ids("LAK", date(2026, 11, 4)) == set()


def test_skater_stats_use_unique_order_and_keep_all_pages(monkeypatch):
    import nhl_common
    import json

    def get(url, *, params):
        assert json.loads(params["sort"]) == [{"property": "playerId", "direction": "ASC"}]
        start = params["start"]
        return {"data": [{"playerId": i} for i in range(start + 1, min(start + 101, 103))],
                "total": 102}

    monkeypatch.setattr(nhl_common, "get_json", get)
    assert list(nhl_common.fetch_skater_stats(20262027)) == list(range(1, 103))
