"""Pregame boundaries and production delivery metadata."""
from datetime import datetime, timedelta, timezone

from nhl_common import Game


def first_puck(games: list[Game]) -> datetime:
    return min(datetime.fromisoformat(g.start_time_utc.replace("Z", "+00:00")) for g in games)


def delivery_deadline(games: list[Game]) -> datetime:
    # Leave a small margin for the Sheets write and the downstream mailer.
    return first_puck(games) - timedelta(minutes=10)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
