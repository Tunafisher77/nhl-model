"""Pregame injury and scratch checks layered on NHL game participation."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any

import requests

from nhl_common import (
    PACIFIC, Game, fetch_game_active_player_ids, fetch_recent_active_skater_ids,
)

ESPN_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries"
NHL_LINEUPS_URL = "https://www.nhl.com/news/nhl-lineup-projections-{season}-season"
NHL_STATUS_URL = "https://www.nhl.com/news/nhl-status-report-news-and-notes-{month}-{day}-{year}"
TEAM_NAMES = {
    "ANA": "Anaheim Ducks", "BOS": "Boston Bruins", "BUF": "Buffalo Sabres",
    "CAR": "Carolina Hurricanes", "CBJ": "Columbus Blue Jackets", "CGY": "Calgary Flames",
    "CHI": "Chicago Blackhawks", "COL": "Colorado Avalanche", "DAL": "Dallas Stars",
    "DET": "Detroit Red Wings", "EDM": "Edmonton Oilers", "FLA": "Florida Panthers",
    "LAK": "Los Angeles Kings", "MIN": "Minnesota Wild", "MTL": "Montreal Canadiens",
    "NJD": "New Jersey Devils", "NSH": "Nashville Predators", "NYI": "New York Islanders",
    "NYR": "New York Rangers", "OTT": "Ottawa Senators", "PHI": "Philadelphia Flyers",
    "PIT": "Pittsburgh Penguins", "SEA": "Seattle Kraken", "SJS": "San Jose Sharks",
    "STL": "St Louis Blues", "TBL": "Tampa Bay Lightning", "TOR": "Toronto Maple Leafs",
    "UTA": "Utah Mammoth", "VAN": "Vancouver Canucks", "VGK": "Vegas Golden Knights",
    "WPG": "Winnipeg Jets", "WSH": "Washington Capitals",
}
SHORT_TEAMS = {
    "ANA": "Ducks", "BOS": "Bruins", "BUF": "Sabres", "CAR": "Hurricanes",
    "CBJ": "Blue Jackets", "CGY": "Flames", "CHI": "Blackhawks", "COL": "Avalanche",
    "DAL": "Stars", "DET": "Red Wings", "EDM": "Oilers", "FLA": "Panthers",
    "LAK": "Kings", "MIN": "Wild", "MTL": "Canadiens", "NJD": "Devils",
    "NSH": "Predators", "NYI": "Islanders", "NYR": "Rangers", "OTT": "Senators",
    "PHI": "Flyers", "PIT": "Penguins", "SEA": "Kraken", "SJS": "Sharks",
    "STL": "Blues", "TBL": "Lightning", "TOR": "Maple Leafs", "UTA": "Mammoth",
    "VAN": "Canucks", "VGK": "Golden Knights", "WPG": "Jets", "WSH": "Capitals",
}


def normalize(value: Any) -> str:
    unaccented = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", unaccented.casefold())


TEAM_BY_NAME = {normalize(code): code for code in TEAM_NAMES}
TEAM_BY_NAME.update({normalize(name): code for code, name in TEAM_NAMES.items()})
TEAM_BY_NAME.update({normalize(name): code for code, name in SHORT_TEAMS.items()})
TEAM_BY_NAME.update({"la": "LAK", "nj": "NJD", "sj": "SJS", "tb": "TBL",
                     "utahhockeyclub": "UTA", "hockeyclub": "UTA", "leafs": "TOR", "caps": "WSH",
                     "vegas": "VGK", "bolts": "TBL"})
UNAVAILABLE = frozenset({
    "out", "injuredreserve", "ir", "ltir", "irlt", "irnr", "longterminjuredreserve", "suspended", "scratch", "scratched",
})


def team_code(name: Any) -> str:
    return TEAM_BY_NAME.get(normalize(name), "")


def timestamp(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


class _ArticleJson(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.active = False
        self.chunks: list[str] = []
        self.articles: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self.active = (dict(attrs).get("type") or "").lower() == "application/ld+json"
            self.chunks = []

    def handle_data(self, data: str) -> None:
        if self.active:
            self.chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.active:
            self.active = False
            try:
                payload = json.loads("".join(self.chunks))
            except ValueError:
                return
            if isinstance(payload, dict) and isinstance(payload.get("articleBody"), str):
                self.articles.append(payload)


def _names(line: str) -> set[str]:
    flat = re.sub(r"\([^)]*\)", "", line)
    flat = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", flat)
    names = set()
    for raw in re.split(r"\s*(?:,|;|\s+--\s+|\s+[–—]\s+)\s*", flat):
        # Require at least two words and reject qualifiers such as 'possibly X'.
        value = raw.strip(" *._")
        if not re.fullmatch(r"[\w.'’\-]+(?:\s+[\w.'’\-]+){1,4}", value):
            continue
        if re.search(r"\b(?:tbd|unknown|questionable|possible|possibly|probable|likely|decision|projected)\b", value, re.I):
            continue
        names.add(normalize(value))
    return names


def parse_official_lineups(html: str, day: date, as_of: datetime) -> dict[str, dict[str, set[str]]]:
    """Extract only target-day projections; ignore stale/future page versions."""
    parser = _ArticleJson()
    parser.feed(html)
    for article in parser.articles:
        published = timestamp(article.get("datePublished"))
        modified = timestamp(article.get("dateModified")) or published
        if (not published or published.astimezone(PACIFIC).date() != day
                or published > as_of or modified > as_of):
            continue
        result: dict[str, dict[str, set[str]]] = defaultdict(lambda: {
            "scratched": set(), "injured": set(), "projected": set(),
        })
        team = ""
        active_day = True
        in_lines = False
        # The live article may append a future weekday's preview without a newline.
        text = re.sub(r"(?<!\n)(##\s+\*\*[A-Z][A-Z ]+\*\*)", r"\n\1", article["articleBody"])
        for raw in text.splitlines():
            line = raw.strip().strip("*").strip()
            weekday = re.fullmatch(r"#{1,4}\s*\**\s*(MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)\**", line, re.I)
            if weekday:
                active_day = weekday.group(1).casefold() == day.strftime("%A").casefold()
                team = ""
                continue
            header = re.fullmatch(r"(.+?)\s+projected lineup", line, re.I)
            if header:
                team = team_code(header.group(1)) if active_day else ""
                in_lines = bool(team)
                continue
            if line.startswith("#") or line.casefold().startswith("status report"):
                team = ""
                in_lines = False
                continue
            if not team or not line:
                continue
            tag = re.match(r"^(Scratched|Injured)\s*:\s*\**\s*(.*)$", line, re.I)
            if tag:
                in_lines = False
                result[team][tag.group(1).casefold()].update(_names(tag.group(2)))
            elif in_lines and "--" in line:
                result[team]["projected"].update(_names(line))
        return dict(result)
    return {}


def parse_espn_injuries(payload: dict[str, Any], as_of: datetime) -> dict[str, set[str]]:
    """Structured definite exclusions only; not Day-to-Day or questionable."""
    report = timestamp(payload.get("timestamp"))
    if not report or report > as_of or as_of - report > timedelta(hours=36):
        return {}
    entries = payload.get("injuries")
    if not isinstance(entries, list):
        return {}
    result: dict[str, set[str]] = defaultdict(set)
    for entry in entries:
        team = team_code(entry.get("displayName"))
        latest: dict[tuple[str, str], tuple[datetime, bool]] = {}
        for injury in entry.get("injuries") or []:
            player = injury.get("athlete") or {}
            nested = player.get("team") or {}
            nested_team = team_code(nested.get("abbreviation") or nested.get("displayName"))
            if team and nested_team and team != nested_team:
                continue
            code = team or nested_team
            name = normalize(player.get("displayName"))
            seen = timestamp(injury.get("date"))
            if not (code and name and seen and seen <= as_of):
                continue
            status = normalize(injury.get("status"))
            definitive_types = ("out", "o", "ir", "ltir", "injuredreserve", "susp", "suspended")
            category = normalize((injury.get("type") or {}).get("abbreviation"))
            unavailable = status in UNAVAILABLE or (not status and category in definitive_types)
            key = code, name
            if key not in latest or seen > latest[key][0]:
                latest[key] = seen, unavailable
        for (code, name), (_, unavailable) in latest.items():
            if unavailable:
                result[code].add(name)
    return dict(result)


def parse_official_status(
    html: str, day: date, as_of: datetime, games: list[Game],
) -> dict[str, set[str]]:
    """Accept explicit advance rulings tied to today's opponent and weekday."""
    parser = _ArticleJson()
    parser.feed(html)
    opponents = {team: other for g in games for team, other in ((g.away, g.home), (g.home, g.away))}
    result: dict[str, set[str]] = defaultdict(set)
    for article in parser.articles:
        published = timestamp(article.get("datePublished"))
        modified = timestamp(article.get("dateModified")) or published
        if (not published or not day - timedelta(days=1) <= published.astimezone(PACIFIC).date() <= day
                or published > as_of or modified > as_of):
            continue
        team = ""
        body = re.sub(r"(?<!\n)(##\s+\*\*)", r"\n\1", article["articleBody"])
        for raw in body.splitlines():
            line = raw.strip().strip("*").strip()
            if line.startswith("##"):
                team = team_code(line.lstrip("#").strip().strip("*"))
                continue
            opponent = opponents.get(team)
            if not opponent:
                continue
            # JSON-LD normally exposes plain text; some variants retain links.
            # Only accept a name at the beginning, not other names in quotes.
            plain = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
            subject = re.match(
                r"^(?:(?:Forward|Defenseman|Goaltender|Center|Goalie)\s+)?"
                r"([A-ZÀ-ÖØ-Þ][\w.'’\-]*(?:\s+[A-ZÀ-ÖØ-Þ][\w.'’\-]*){1,3})\s+(.+)$",
                plain,
            )
            if not subject:
                continue
            clause = re.split(r"[.!?]", subject.group(2), maxsplit=1)[0][:340]
            ruling = re.search(r"\b(?:will not play|won't play|will miss|has been ruled out|was ruled out)\b([^.!?]{0,150})", clause, re.I)
            if not ruling or re.search(r"\b(?:if|unless|in case|possibly|might|may|could)\b", clause, re.I):
                continue
            phrase = ruling.group(1).casefold()
            if (not re.search(r"\b" + day.strftime("%A").casefold() + r"\b", phrase)
                    or not re.search(r"\b" + re.escape(SHORT_TEAMS.get(opponent, "?").casefold()) + r"\b", phrase)):
                continue
            result[team].add(normalize(subject.group(1)))
    return dict(result)


def _fetch_status(day: date, as_of: datetime, games: list[Game]) -> dict[str, set[str]]:
    yesterday = day - timedelta(days=1)
    url = NHL_STATUS_URL.format(month=yesterday.strftime("%B").lower(), day=yesterday.day, year=yesterday.year)
    response = requests.get(url, timeout=(5, 10))
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return parse_official_status(response.text, day, as_of, games)


def _fetch_official(day: date, as_of: datetime) -> dict[str, dict[str, set[str]]]:
    year = day.year if day.month >= 7 else day.year - 1
    url = NHL_LINEUPS_URL.format(season=f"{year}-{str(year + 1)[-2:]}")
    response = requests.get(url, timeout=(5, 10))
    response.raise_for_status()
    return parse_official_lineups(response.text, day, as_of)


def _fetch_espn(as_of: datetime) -> dict[str, set[str]]:
    response = requests.get(ESPN_INJURIES_URL, timeout=(5, 10))
    response.raise_for_status()
    return parse_espn_injuries(response.json(), as_of)


def apply_availability(
    games: list[Game], pool: dict[str, list[dict[str, Any]]], day: date, *,
    as_of: datetime | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Preserve dressed/last-game eligibility and layer in explicit exclusions."""
    as_of = as_of or datetime.now(timezone.utc)
    sources: dict[str, str] = {}
    try:
        official = _fetch_official(day, as_of)
        sources["nhl_lineups"] = "available" if official else "not published or stale"
    except (requests.RequestException, ValueError, TypeError) as exc:
        official = {}
        sources["nhl_lineups"] = f"unavailable ({type(exc).__name__})"
    status_out: dict[str, set[str]] = {}
    if any(team not in official for g in games for team in (g.home, g.away)):
        try:
            status_out = _fetch_status(day, as_of, games)
            sources["nhl_status_report"] = "available" if status_out else "no explicit matchup rulings"
        except (requests.RequestException, ValueError, TypeError) as exc:
            sources["nhl_status_report"] = f"unavailable ({type(exc).__name__})"
    try:
        espn = _fetch_espn(as_of)
        sources["espn_injuries"] = "available" if espn else "no definite exclusions or stale"
    except (requests.RequestException, ValueError, TypeError) as exc:
        espn = {}
        sources["espn_injuries"] = f"unavailable ({type(exc).__name__})"
    output: dict[str, list[dict[str, Any]]] = {}
    details: dict[str, Any] = {}
    last_game: dict[str, set[int]] = {}
    for game in games:
        try:
            dressed = fetch_game_active_player_ids(game.game_id)
        except Exception as exc:
            print(f"Warning: today's dressed list unavailable for {game.game_id}: {exc}")
            dressed = set()
        for team in (game.away, game.home):
            candidates = pool.get(team, [])
            ids = {p["player_id"] for p in candidates}
            verified = dressed & ids
            removed = []
            base = "today_dressed"
            if not verified:
                base = "last_completed"
                if team not in last_game:
                    try:
                        last_game[team] = fetch_recent_active_skater_ids(team, day)
                    except Exception as exc:
                        print(f"Warning: last completed NHL lineup unavailable for {team}: {exc}")
                        last_game[team] = set()
                verified = last_game[team] & ids
                negative = official.get(team, {})
                scratched = negative.get("scratched", set())
                projected = negative.get("projected", set())
                injured = (negative.get("injured", set()) | status_out.get(team, set())) - projected
                espn_out = espn.get(team, set()) - projected
                for p in candidates:
                    name = normalize(p.get("name"))
                    if p["player_id"] in verified and name in scratched | injured | espn_out:
                        verified.remove(p["player_id"])
                        source = "NHL scratch" if name in scratched else "NHL injury" if name in injured else "ESPN OUT/IR"
                        removed.append({"player_id": p["player_id"], "name": p["name"], "reason": source})
            output[team] = [p for p in candidates if p["player_id"] in verified]
            details[team] = {"base": base, "eligible": len(output[team]), "excluded": removed}
    return output, {"sources": sources, "teams": details}
