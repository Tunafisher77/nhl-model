import json
from datetime import date, datetime, timezone
from unittest.mock import patch

import requests

from nhl_availability import apply_availability, parse_espn_injuries, parse_official_lineups, parse_official_status
from nhl_common import Game

DAY = date(2026, 11, 29)
AS_OF = datetime(2026, 11, 29, 20, 30, tzinfo=timezone.utc)
GAME = Game(2026020429, DAY.isoformat(), "2026-11-29T22:00:00Z", "VAN", "BOS", 2)


def lineup_page(body: str, published: str = "2026-11-29T17:30:00Z",
                modified: str = "2026-11-29T19:15:00Z") -> str:
    data = dict(articleBody=body, datePublished=published, dateModified=modified)
    return '<script type="application/ld&#x2B;json">' + json.dumps(data) + "</script>"


LINEUPS = lineup_page("""## **CANUCKS at BRUINS**
**Canucks projected lineup**
Filip Hronek -- Quinn Hughes
***Injured:** Elias Pettersson (upper body, recovery ongoing)*
**Bruins projected lineup**
Morgan Geekie -- Pavel Zacha -- Viktor Arvidsson
***Scratched:** Johnny Beecher*
***Injured:** David Pastrnak (lower body), Elias Lindholm (lower body)*
***Status report***
A possible future game.## **MONDAY**
**Kings projected lineup**
***Injured:** Adrian Kempe (upper body)*
""")


def injury(name: str, status: str, stamp: str = "2026-11-29T19:10:00Z"):
    return {"athlete": {"displayName": name, "team": {"abbreviation": "LA"}},
            "status": status, "date": stamp}


def test_official_scratch_and_injury_parse_and_future_sections_ignored():
    result = parse_official_lineups(LINEUPS, DAY, AS_OF)
    assert result["BOS"]["injured"] == {"davidpastrnak", "eliaslindholm"}
    assert result["BOS"]["scratched"] == {"johnnybeecher"}
    assert "morgangeekie" in result["BOS"]["projected"]
    assert result["VAN"]["injured"] == {"eliaspettersson"}
    assert "LAK" not in result


def test_stale_and_future_official_reports_are_ignored():
    assert not parse_official_lineups(lineup_page("news", "2026-11-28T17:00:00Z"), DAY, AS_OF)
    assert not parse_official_lineups(lineup_page("news", modified="2026-11-29T21:00:00Z"), DAY, AS_OF)


def test_espn_team_alias_accents_and_definitive_current_status_only():
    payload = {"timestamp": "2026-11-29T20:15:00Z", "injuries": [{
        "displayName": "Los Angeles Kings", "injuries": [
            injury("Anže Kopitar", "Injured Reserve"),
            injury("Quinton Byfield", "Day-To-Day"),
            injury("Adrian Kempe", "Out", "2026-11-29T21:00:00Z"),
            injury("Trevor Moore", "Out", "2026-11-29T18:00:00Z"),
            injury("Trevor Moore", "Active"),
        ],
    }]}
    assert parse_espn_injuries(payload, AS_OF) == {"LAK": {"anzekopitar"}}
    stale = {**payload, "timestamp": "2026-11-27T00:00:00Z"}
    assert not parse_espn_injuries(stale, AS_OF)


def test_officially_out_pastrnak_not_reintroduced_by_yesterdays_lineup_and_espm_down():
    pool = {"BOS": [{"player_id": 1, "name": "David Pastrňák"},
                    {"player_id": 2, "name": "Morgan Geekie"},
                    {"player_id": 3, "name": "Johnny Beecher"}],
            "VAN": [{"player_id": 4, "name": "Elias Pettersson"}]}
    official = parse_official_lineups(LINEUPS, DAY, AS_OF)
    with patch("nhl_availability._fetch_official", return_value=official) as first, \
         patch("nhl_availability._fetch_espn", side_effect=requests.ConnectionError) as second, \
         patch("nhl_availability.fetch_game_active_player_ids", return_value=set()), \
         patch("nhl_availability.fetch_recent_active_skater_ids", return_value={1, 2, 3, 4}):
        eligible, diagnostics = apply_availability([GAME], pool, DAY, as_of=AS_OF)
    assert [p["player_id"] for p in eligible["BOS"]] == [2]
    assert not eligible["VAN"]
    assert {p["reason"] for p in diagnostics["teams"]["BOS"]["excluded"]} == {"NHL injury", "NHL scratch"}
    first.assert_called_once()
    second.assert_called_once()


def test_same_day_dress_and_projected_return_override_stale_espn_but_never_admit_unverified():
    pool = {"BOS": [{"player_id": 1, "name": "David Pastrňák"}],
            "VAN": [{"player_id": 2, "name": "Filip Hronek"},
                    {"player_id": 3, "name": "Elias Pettersson"}]}
    official = parse_official_lineups(LINEUPS, DAY, AS_OF)
    with patch("nhl_availability._fetch_official", return_value=official), \
         patch("nhl_availability._fetch_espn", return_value={"VAN": {"filiphronek"}}), \
         patch("nhl_availability.fetch_game_active_player_ids", return_value={1}), \
         patch("nhl_availability.fetch_recent_active_skater_ids", return_value={2}):
        eligible, diagnostics = apply_availability([GAME], pool, DAY, as_of=AS_OF)
    assert [p["player_id"] for p in eligible["BOS"]] == [1]
    assert [p["player_id"] for p in eligible["VAN"]] == [2]
    assert diagnostics["teams"]["BOS"]["base"] == "today_dressed"


def test_total_data_failure_still_fails_closed_on_player_eligibility():
    with patch("nhl_availability._fetch_official", side_effect=requests.Timeout), \
         patch("nhl_availability._fetch_espn", side_effect=ValueError), \
         patch("nhl_availability._fetch_status", side_effect=requests.Timeout), \
         patch("nhl_availability.fetch_game_active_player_ids", return_value=set()), \
         patch("nhl_availability.fetch_recent_active_skater_ids", side_effect=ValueError):
        eligible, diagnostics = apply_availability([GAME], {"BOS": [{"player_id": 1, "name": "David Pastrňák"}]}, DAY, as_of=AS_OF)
    assert not eligible["BOS"]
    assert "unavailable" in diagnostics["sources"]["nhl_lineups"]


def test_prior_night_report_confirms_only_explicit_out_for_target_matchup():
    report = lineup_page("""## **Boston Bruins**
David Pastrnak is day to day and will not play against the Vancouver Canucks on Sunday.
Other Player may be out against the Vancouver Canucks on Sunday.
Third Player will not play if sore against the Vancouver Canucks on Sunday.
Fourth Player will not play against the Red Wings on Monday.
""", published="2026-11-29T02:15:00Z", modified="2026-11-29T03:06:25Z")
    morning = datetime(2026, 11, 29, 13, 0, tzinfo=timezone.utc)
    status = parse_official_status(report, DAY, morning, [GAME])
    assert status == {"BOS": {"davidpastrnak"}}
    with patch("nhl_availability._fetch_official", return_value={}), \
         patch("nhl_availability._fetch_status", return_value=status), \
         patch("nhl_availability._fetch_espn", return_value={}), \
         patch("nhl_availability.fetch_game_active_player_ids", return_value=set()), \
         patch("nhl_availability.fetch_recent_active_skater_ids", return_value={1}):
        eligible, diag = apply_availability([GAME], {"BOS": [{"player_id": 1, "name": "David Pastrnak"}]},
                                            DAY, as_of=morning)
    assert not eligible["BOS"]
    assert diag["sources"]["nhl_status_report"] == "available"
