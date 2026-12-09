"""Whole days chosen in a filter, read in the organization's time zone (``organization_settings.time_zone``)."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.domain.exceptions.domain_errors import ValidationFailed


def local_day_range(
    date_from: date | None, date_to: date | None, time_zone: str | None
) -> tuple[datetime | None, datetime | None]:
    """(start of ``date_from``, start of the day after ``date_to``) in ``time_zone``; either may be open (None).
    ``date_to`` includes that whole day. An unknown time zone falls back to UTC."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise ValidationFailed("The start date must not be after the end date.", code="INVALID_DATE_RANGE")
    try:
        zone = ZoneInfo(time_zone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    since = None if date_from is None else datetime.combine(date_from, time.min, zone)
    until = None if date_to is None else datetime.combine(date_to + timedelta(days=1), time.min, zone)
    return since, until
