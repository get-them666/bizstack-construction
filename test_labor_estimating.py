"""Regression coverage for active-hour vs calendar-day estimating."""
import labor_estimating


def test_small_partition_uses_active_hours_not_calendar_days():
    result = labor_estimating.small_partition_wall()
    assert result["active_hours"] == (18.0, 24.0)
    assert result["billable_hours"] == result["active_hours"]
    assert result["calendar_days"] == (3, 5)
    # The schedule span is not a labor quantity: 4 calendar days x 8 = 32 h.
    assert result["active_hours"][1] < result["calendar_days"][1] * 8


def test_stair_modifier_adds_hours_without_changing_calendar_span():
    base = labor_estimating.small_partition_wall()
    modified = labor_estimating.small_partition_wall(stair_railing=True)
    assert modified["active_hours"] == (21.0, 29.0)
    assert modified["calendar_days"] == base["calendar_days"]
    assert modified["trip_fee"] == labor_estimating.TRIP_FEE


def test_short_return_visit_is_a_flat_fee_not_an_eight_hour_day():
    two_hour_visit = labor_estimating.labor_cost(2.0, short_return_visits=1)
    assert two_hour_visit == 2.0 * labor_estimating.DEFAULT_RATE + labor_estimating.TRIP_FEE
    assert two_hour_visit < 8 * labor_estimating.DEFAULT_RATE


def test_complexity_hours_are_explicit_not_hidden_in_the_calendar():
    result = labor_estimating.small_partition_wall(complexity_hours=2.0)
    assert result["active_hours"] == (20.0, 26.0)
    assert result["calendar_days"] == labor_estimating.BASE_CALENDAR_DAYS
