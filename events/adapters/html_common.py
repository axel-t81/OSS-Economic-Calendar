"""Shared validation for monthly HTML publisher releases."""

from collections.abc import Sequence
from datetime import date

from ..collector import CollectionFetchError
from ..models import Event
from .base import shift_month

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
MONTH_PATTERN = "|".join(_MONTHS)


def month_label(period: date) -> str:
    return f"{_MONTHS[period.month - 1]} {period.year}"


def month_name(period: date) -> str:
    return _MONTHS[period.month - 1]


def single_period(events: Sequence[Event], supported: frozenset[str]) -> date:
    """Require exact indicator names and one first-of-month reference period."""
    if not events:
        raise CollectionFetchError("publisher adapter received no events")
    identities = set()
    for event in events:
        name = event.indicator.name
        if name not in supported:
            raise CollectionFetchError("publisher adapter received an unsupported indicator")
        identity = (name, event.reference_period)
        if identity in identities:
            raise CollectionFetchError(
                f"duplicate requested result for {name} · {event.reference_period}"
            )
        identities.add(identity)
    periods = {event.reference_period for event in events}
    if len(periods) != 1:
        raise CollectionFetchError("publisher adapter received mixed reference periods")
    period = periods.pop()
    shift_month(period, 0)
    return period
