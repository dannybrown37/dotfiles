"""Tests for fleet.clock: what `--at` text means, with a fake clock."""

import time
from collections.abc import Iterator
from datetime import datetime

import pytest

from fleet.clock import describe_wait, parse_start, show_time


@pytest.fixture(autouse=True)
def new_york(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv('TZ', 'America/New_York')
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def at(text: str, fold: int = 0) -> float:
    return datetime.fromisoformat(text).replace(fold=fold).timestamp()


NIGHT = '2026-12-28 23:30'


@pytest.mark.parametrize(
    ('text', 'now', 'expected'),
    [
        ('2:22am', NIGHT, '2026-12-29 02:22'),
        ('2:22 AM', NIGHT, '2026-12-29 02:22'),
        ('02:22', NIGHT, '2026-12-29 02:22'),
        ('2am', NIGHT, '2026-12-29 02:00'),
        ('11:45pm', NIGHT, '2026-12-28 23:45'),
        ('23:30', NIGHT, '2026-12-29 23:30'),
        ('12am', NIGHT, '2026-12-29 00:00'),
        ('12pm', NIGHT, '2026-12-29 12:00'),
        ('tomorrow 9am', NIGHT, '2026-12-29 09:00'),
        ('Tomorrow 09:05', '2026-12-28 00:30', '2026-12-29 09:05'),
        ('today 23:59', NIGHT, '2026-12-28 23:59'),
        ('2026-12-29 02:22', NIGHT, '2026-12-29 02:22'),
        ('2026-12-29T02:22', NIGHT, '2026-12-29 02:22'),
        ('  2027-01-02   2:22pm ', NIGHT, '2027-01-02 14:22'),
        # Clocks go forward on 2027-03-14: 02:22 is not shown that night.
        ('2:22am', '2027-03-13 23:30', '2027-03-15 02:22'),
    ],
)
def test_parse_start(text: str, now: str, expected: str) -> None:
    assert parse_start(text, at(now)) == at(expected)


def test_repeated_hour_uses_the_second_showing_once_the_first_is_past() -> (
    None
):
    first = at('2026-11-01 01:30')
    second = at('2026-11-01 01:30', fold=1)
    assert parse_start('1:30am', first - 60) == first
    assert parse_start('1:30am', first + 60) == second


@pytest.mark.parametrize(
    ('text', 'reason'),
    [
        ('', 'cannot read'),
        ('soon', 'cannot read'),
        ('2', 'cannot read'),
        ('9 am tomorrow', 'cannot read'),
        ('25:00', 'no such time'),
        ('2:60am', 'no such time'),
        ('13pm', 'no such time'),
        ('0am', 'no such time'),
        ('2026-02-30 09:00', 'no such date'),
        ('2026-12-27 09:00', 'in the past'),
        ('today 9am', 'in the past'),
        ('2027-03-14 02:22', 'clocks go forward'),
    ],
)
def test_parse_start_says_what_is_wrong(text: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        parse_start(text, at(NIGHT))


def test_show_time_has_date_time_and_zone() -> None:
    assert show_time(at('2026-12-29 02:22')) == 'Tue 2026-12-29 02:22 EST'


@pytest.mark.parametrize(
    ('seconds', 'expected'),
    [
        (20, 'less than a minute'),
        (60, '1m'),
        (3600, '1h 0m'),
        (10320, '2h 52m'),
        (90000, '1d 1h'),
    ],
)
def test_describe_wait(seconds: float, expected: str) -> None:
    assert describe_wait(seconds) == expected
