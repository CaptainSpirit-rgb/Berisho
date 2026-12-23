"""US stock market days: which daily close should be available by now.

Used to notice when the price source is a day behind for every stock at once, which looks
like an ordinary report with yesterday's moves called "today".
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
CLOSE_KNOWN = dt.time(18, 0)  # New York time: two hours after the bell


def _nth(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year: int) -> dt.date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return dt.date(year, month, day + 1)


def holidays(year: int) -> set[dt.date]:
    """Full-day NYSE holidays. One-off closures (a day of mourning) aren't covered."""

    def observed(month: int, day: int) -> dt.date:
        d = dt.date(year, month, day)
        return d + dt.timedelta(days={5: -1, 6: 1}.get(d.weekday(), 0))

    last_may = dt.date(year, 5, 31)
    days = {
        _nth(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth(year, 2, 0, 3),  # Presidents' Day
        _easter(year) - dt.timedelta(days=2),  # Good Friday
        last_may - dt.timedelta(days=last_may.weekday()),  # Memorial Day
        observed(6, 19),
        observed(7, 4),
        _nth(year, 9, 0, 1),  # Labor Day
        _nth(year, 11, 3, 4),  # Thanksgiving
        observed(12, 25),
    }
    new_year = dt.date(year, 1, 1)
    if new_year.weekday() != 5:  # on a Saturday it isn't made up on the Friday before
        days.add(observed(1, 1))
    return days


def is_trading_day(day: dt.date) -> bool:
    return day.weekday() < 5 and day not in holidays(day.year)


def last_close_day(now: dt.datetime) -> dt.date:
    """The newest trading day whose closing prices should be out at ``now``."""
    local = now.astimezone(NEW_YORK)
    day = local.date()
    if local.time() < CLOSE_KNOWN:
        day -= dt.timedelta(days=1)
    while not is_trading_day(day):
        day -= dt.timedelta(days=1)
    return day
