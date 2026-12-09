"""Whole-day filters read in the organization's time zone (manual report and notification filters)."""

from datetime import UTC, date, datetime

import pytest

from src.application.use_cases.date_range import local_day_range
from src.domain.exceptions.domain_errors import ValidationFailed


def test_days_are_read_in_the_organization_time_zone_and_include_the_last_day() -> None:
    since, until = local_day_range(date(2026, 12, 2), date(2026, 12, 3), "Asia/Karachi")
    assert since == datetime(2026, 12, 1, 19, 0, tzinfo=UTC)  # midnight in Karachi (UTC+5)
    assert until == datetime(2026, 12, 3, 19, 0, tzinfo=UTC)  # the end of 3 December there


def test_open_ends_unknown_zones_and_reversed_ranges() -> None:
    assert local_day_range(None, None, "UTC") == (None, None)
    since, until = local_day_range(date(2026, 12, 2), None, "Not/A_Zone")
    assert since == datetime(2026, 12, 2, tzinfo=UTC) and until is None
    with pytest.raises(ValidationFailed) as refused:
        local_day_range(date(2026, 12, 3), date(2026, 12, 2), "UTC")
    assert refused.value.code == "INVALID_DATE_RANGE"
