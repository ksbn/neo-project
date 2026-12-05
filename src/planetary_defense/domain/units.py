"""Distance units, following NASA NeoWs conventions.

NeoWs reports ``miss_distance.lunar`` as ``astronomical * 389`` (checked against
live responses), so one lunar distance (LD) is 1/389 AU = 384,570 km here, not
the 384,400 km mean Earth-Moon distance. Using NASA's convention keeps every LD
figure in the app consistent with what NASA publishes.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Final

AU_KM: Final = 149_597_870.7  # IAU 2012 astronomical unit
LD_PER_AU: Final = 389.0  # NeoWs convention
LUNAR_DISTANCE_KM: Final = AU_KM / LD_PER_AU


def km_to_ld(km: float) -> float:
    return km / LUNAR_DISTANCE_KM


def au_to_ld(au: float) -> float:
    return au * LD_PER_AU


#: NeoWs gives most passes as a day only; "when" places them at midday UTC, so it is right to about 12 hours.
ASSUMED_PASS_TIME: Final = time(12, 0, tzinfo=UTC)
PASS_TIME_NOTE: Final = "Pass times are days only: 'when' assumes 12:00 UTC, so it is right to about 12 hours."


def pass_when(day: date, now: datetime) -> str:
    """How long ago or ahead a pass is, as people say it: hours within two days, then days.

    >>> pass_when(date(2026, 12, 4), datetime(2026, 12, 5, 9, 0, tzinfo=UTC))
    'about 21 hours ago'
    """
    hours = (datetime.combine(day, ASSUMED_PASS_TIME) - now).total_seconds() / 3600
    if abs(hours) < 1:
        return "about now"
    if abs(hours) < 48:
        span = f"{round(abs(hours))} hour{'s' if round(abs(hours)) != 1 else ''}"
    else:
        days = round(abs(hours) / 24)
        span = f"{days} days"
    return f"about {span} ago" if hours < 0 else f"in about {span}"
