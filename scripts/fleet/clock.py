"""Read the time given to `fleet new --at`, in the PC's own time zone."""

import re
from datetime import date, datetime, time, timedelta

EXAMPLES = '2:22am, 02:22, "tomorrow 9am" or "2026-12-29 02:22"'
START_TEXT = re.compile(
    r'(?:(?P<day>today|tomorrow|\d{4}-\d{2}-\d{2})(?:\s+|t(?=\d)))?'
    r'(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]m)?',
)
HOURS_IN_HALF_DAY = 12
# A clock change can hide a time for one night, never two in a row.
DAYS_TO_LOOK_AHEAD = 3


def read_time(text: str, match: re.Match[str]) -> time:
    hour, minute = int(match['hour']), int(match['minute'] or 0)
    if match['half']:
        if not 1 <= hour <= HOURS_IN_HALF_DAY:
            msg = f'--at {text!r}: no such time'
            raise ValueError(msg)
        hour = hour % HOURS_IN_HALF_DAY
        hour += HOURS_IN_HALF_DAY if match['half'] == 'pm' else 0
    try:
        return time(hour, minute)
    except ValueError:
        msg = f'--at {text!r}: no such time'
        raise ValueError(msg) from None


def read_day(text: str, day: str, today: date) -> date:
    if day in {'today', 'tomorrow'}:
        return today + timedelta(days=day == 'tomorrow')
    try:
        return date.fromisoformat(day)
    except ValueError:
        msg = f'--at {text!r}: no such date'
        raise ValueError(msg) from None


def showings(day: date, clock: time) -> list[float]:
    """When the clock shows this: twice, once or never if clocks change."""
    wall = datetime.combine(day, clock)
    stamps = {wall.replace(fold=fold).timestamp() for fold in (0, 1)}
    return sorted(
        stamp for stamp in stamps if datetime.fromtimestamp(stamp) == wall
    )


def parse_start(text: str, now: float) -> float:
    match = START_TEXT.fullmatch(text.strip().lower())
    if match is None or not (match['minute'] or match['half']):
        msg = f'cannot read --at {text!r}; use {EXAMPLES}'
        raise ValueError(msg)
    clock = read_time(text, match)
    today = datetime.fromtimestamp(now).date()
    if match['day'] is None:
        return next(
            stamp
            for ahead in range(DAYS_TO_LOOK_AHEAD)
            for stamp in showings(today + timedelta(days=ahead), clock)
            if stamp > now
        )
    stamps = showings(read_day(text, match['day'], today), clock)
    if not stamps:
        msg = f'--at {text!r}: the clocks go forward past that time that day'
        raise ValueError(msg)
    for stamp in stamps:
        if stamp > now:
            return stamp
    msg = f'--at {text!r} is in the past: it is now {show_time(now)}'
    raise ValueError(msg)


def show_time(stamp: float) -> str:
    return (
        datetime.fromtimestamp(stamp)
        .astimezone()
        .strftime(
            '%a %Y-%m-%d %H:%M %Z',
        )
    )


def describe_wait(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, days = minutes // 60, minutes // 1440
    if days:
        return f'{days}d {hours % 24}h'
    if hours:
        return f'{hours}h {minutes % 60}m'
    return f'{minutes}m' if minutes else 'less than a minute'
