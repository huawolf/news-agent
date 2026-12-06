"""Weekday + time schedules, and their cron form.

The console edits a push plan as weekday names plus ``HH:MM``; the scheduler
and the config file store it as a cron expression. Both directions live here
so the console, the config and a user's own plan never disagree about what a
schedule means.
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def cron_to_schedule(cron: str) -> Optional[Dict]:
    """Decode a simple minute/hour/weekdays cron into a schedule row.

    Only the shape the console writes is supported: a fixed minute and hour
    with either ``*`` or a weekday list. Anything else returns ``None`` so a
    hand-written cron is left alone rather than silently reinterpreted.
    """
    parts = str(cron or "").split()
    if len(parts) != 5 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    minute, hour = int(parts[0]), int(parts[1])
    if not (0 <= minute < 60 and 0 <= hour < 24) or parts[2:4] != ["*", "*"]:
        return None
    weekday_field = parts[4].lower()
    if weekday_field == "*":
        days = list(WEEKDAYS)
    else:
        day_values = set()
        for token in weekday_field.split(","):
            if token in WEEKDAYS:
                day_values.add(token)
            elif token.isdigit() and 0 <= int(token) <= 7:
                day_values.add(WEEKDAYS[(int(token) - 1) % 7])
            else:
                return None
        if not day_values:
            return None
        days = [day for day in WEEKDAYS if day in day_values]
    return {"days": days, "time": f"{hour:02d}:{minute:02d}"}


def schedule_to_cron(days: Iterable[str], value: str) -> str:
    """Encode a schedule row as the cron expression the scheduler reads."""
    hour, minute = value.split(":")
    weekdays = ",".join(day for day in WEEKDAYS if day in days)
    return f"{int(minute)} {int(hour)} * * {weekdays}"


def schedules_from_crons(crons: Iterable[str]) -> List[Dict]:
    """Decode a list of cron expressions into schedule rows.

    A cron the decoder does not understand is skipped: a user's plan is a
    convenience, never a reason to stop delivering.
    """
    rows: List[Dict] = []
    for cron in crons:
        parsed = cron_to_schedule(cron)
        if parsed is not None:
            rows.append(parsed)
    return rows


__all__ = [
    "WEEKDAYS",
    "cron_to_schedule",
    "schedule_to_cron",
    "schedules_from_crons",
]
