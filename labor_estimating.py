"""Active labor-hour benchmarks for multi-step interior carpentry and drywall.

Calendar duration is not billable time: drywall mud coats, sanding, primer and
paint need overnight drying/curing, during which nobody is on site. Estimate
active hours per task and charge a flat trip fee for short return visits.

No customer data, no database access, no outbound calls.
"""
from __future__ import annotations

# Active hours (low, high) for a standard ~7 ft x 9 ft interior partition wall:
# one 32 in doorway, both faces drywalled, 3-coat mud/tape/sand, pre-hung door
# set, base/crown trim and paint. Sum = 18.0-24.0 hours.
SMALL_PARTITION_TASKS: dict[str, tuple[float, float]] = {
    "layout_and_protection": (1.0, 1.0),
    "framing_plates_header": (5.5, 6.0),
    "hang_drywall": (2.0, 3.0),
    "tape_three_mud_coats": (2.0, 3.0),
    "sand_and_detail": (1.5, 2.0),
    "primer_two_wall_coats": (2.0, 3.0),
    "prehung_door_hardware": (1.5, 2.0),
    "base_crown_caulk_fill": (2.0, 3.0),
    "final_cleanup": (0.5, 1.0),
}

STAIR_RAILING_MODIFIER = (3.0, 5.0)
BASE_CALENDAR_DAYS = (3, 5)
SHORT_RETURN_VISIT_HOURS = 2.0
TRIP_FEE = 150.0
DEFAULT_RATE = 110.0  # Hampton Roads skilled carpentry band, construction_knowledge.md 19


def small_partition_wall(*, stair_railing: bool = False,
                         complexity_hours: float = 0.0) -> dict:
    """Active-hour and calendar-day estimate for a small interior partition wall."""
    low = sum(pair[0] for pair in SMALL_PARTITION_TASKS.values())
    high = sum(pair[1] for pair in SMALL_PARTITION_TASKS.values())
    if stair_railing:
        low += STAIR_RAILING_MODIFIER[0]
        high += STAIR_RAILING_MODIFIER[1]
    low += complexity_hours
    high += complexity_hours
    return {
        "active_hours": (round(low, 1), round(high, 1)),
        "calendar_days": BASE_CALENDAR_DAYS,
        "short_return_visits": 2,
        "trip_fee": TRIP_FEE,
        "billable_hours": (round(low, 1), round(high, 1)),
        "note": "Calendar days include overnight dry; never multiply by 8 hours.",
    }


def labor_cost(active_hours: float, *, rate_per_hour: float = DEFAULT_RATE,
               short_return_visits: int = 0) -> float:
    """Labor dollars from active hours plus flat fees for short return visits."""
    return round(active_hours * rate_per_hour + short_return_visits * TRIP_FEE, 2)
