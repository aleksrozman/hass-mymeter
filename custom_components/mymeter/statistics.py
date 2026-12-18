"""Pure statistics and anti-double-counting series helpers.

This module intentionally has zero Home Assistant imports so every calculation
can be tested standalone in plain Python and reused by both the HA coordinator
and the local verification CLI.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from .models import CumulativePoint, MeasurementUnit, MeterStatistics, UsagePoint

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UpsertPlan:
    """Result of planning a backfill or incremental statistics write."""

    should_write: bool
    reason: str
    upsert_points: list[UsagePoint]
    anchor_before_ts: datetime | None


def normalize_usage_points(
    points: Iterable[UsagePoint],
    *,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
) -> list[UsagePoint]:
    """Normalize, filter, clamp, and deduplicate hourly readings by UTC hour.

    Duplicate rows resolving to the same UTC hour keep the last seen value
    rather than summing, preventing accidental double counting.
    """
    deduped: dict[datetime, float] = {}
    for pt in points:
        ts_utc = pt.timestamp_utc.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        if start_utc is not None and ts_utc < start_utc:
            continue
        if end_utc is not None and ts_utc > end_utc:
            continue
        usage = float(pt.usage)
        if usage < 0:
            _LOGGER.warning(
                "Clamping negative consumption value (%s) at %s to 0.0",
                usage,
                ts_utc.isoformat(),
            )
            usage = 0.0
        deduped[ts_utc] = usage

    return [UsagePoint(timestamp_utc=ts, usage=deduped[ts]) for ts in sorted(deduped)]


def plan_incremental_upsert(
    points: list[UsagePoint],
    *,
    last_recorded_ts: datetime | None,
    overlap_days: int,
) -> UpsertPlan:
    """Plan a safe backfill or incremental overwrite without double-counting.

    Invariants enforced:
    - First run (last_recorded_ts is None): writes the full sorted history from 0.0.
    - Incremental run: overwrites `[last_recorded_ts - overlap_days, latest]`.
    - Truncated response guard: if the newest fetched timestamp is strictly older
      than `last_recorded_ts`, aborts the write so mid-history overwrites cannot
      create a cumulative-sum discontinuity at `last_recorded_ts`.
    """
    normalized = normalize_usage_points(points)
    if not normalized:
        return UpsertPlan(
            should_write=False,
            reason="no_points",
            upsert_points=[],
            anchor_before_ts=None,
        )

    if last_recorded_ts is None:
        return UpsertPlan(
            should_write=True,
            reason="initial_backfill",
            upsert_points=normalized,
            anchor_before_ts=None,
        )

    last_utc = last_recorded_ts.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    overlap_start = last_utc - timedelta(days=overlap_days)
    upsert_points = [pt for pt in normalized if pt.timestamp_utc >= overlap_start]

    if not upsert_points:
        return UpsertPlan(
            should_write=False,
            reason="no_points_in_overlap",
            upsert_points=[],
            anchor_before_ts=None,
        )

    if upsert_points[-1].timestamp_utc < last_utc:
        _LOGGER.warning(
            "Aborting recorder write: newest fetched reading (%s) is older than "
            "last recorded statistic (%s)",
            upsert_points[-1].timestamp_utc.isoformat(),
            last_utc.isoformat(),
        )
        return UpsertPlan(
            should_write=False,
            reason="truncated_response",
            upsert_points=[],
            anchor_before_ts=None,
        )

    return UpsertPlan(
        should_write=True,
        reason="incremental_overwrite",
        upsert_points=upsert_points,
        anchor_before_ts=upsert_points[0].timestamp_utc,
    )


def cost_per_native_unit(water_cost_option: float, unit: MeasurementUnit) -> float:
    """Convert configured water cost option into cost per 1 native reading unit.

    For gallons and liters, water utilities typically quote rates per 1,000 units.
    For CCF, ft³, and m³, rates are quoted per 1 native unit.
    """
    if water_cost_option <= 0:
        return 0.0
    if unit in (MeasurementUnit.GALLONS, MeasurementUnit.LITERS):
        return water_cost_option / 1000.0
    return water_cost_option


def compute_hourly_series(
    points: list[UsagePoint],
    *,
    anchor_usage_sum: float,
    anchor_cost_sum: float,
    cost_per_unit: float,
) -> list[CumulativePoint]:
    """Build monotonic hourly consumption and cost series from independent anchors."""
    usage_sum = float(anchor_usage_sum)
    cost_sum = float(anchor_cost_sum)
    series: list[CumulativePoint] = []

    for pt in points:
        usage = max(0.0, float(pt.usage))
        cost = usage * cost_per_unit
        usage_sum += usage
        cost_sum += cost
        series.append(
            CumulativePoint(
                timestamp_utc=pt.timestamp_utc,
                usage=round(usage, 6),
                usage_sum=round(usage_sum, 6),
                cost=round(cost, 6),
                cost_sum=round(cost_sum, 6),
            )
        )

    return series


def compute_meter_statistics(
    points: Iterable[UsagePoint],
    tz_name: str,
    *,
    window_days: int = 30,
) -> MeterStatistics:
    """Compute 30-day weekday/weekend/overall averages, peak day, and latest daily usage.

    Hourly points are grouped by local calendar date in `tz_name`. If the final
    date in the dataset does not yet include hour 23 (an in-progress trailing day),
    it is excluded from complete-day statistics so averages are not artificially
    dragged downward.
    """
    normalized = normalize_usage_points(points)
    if not normalized:
        return MeterStatistics()

    tz = ZoneInfo(tz_name)
    daily_totals: dict[date, float] = defaultdict(float)
    daily_max_hour: dict[date, int] = {}

    for pt in normalized:
        local_dt = pt.timestamp_utc.astimezone(tz)
        local_day = local_dt.date()
        daily_totals[local_day] = round(daily_totals[local_day] + pt.usage, 6)
        prev_max = daily_max_hour.get(local_day, -1)
        if local_dt.hour > prev_max:
            daily_max_hour[local_day] = local_dt.hour

    sorted_days = sorted(daily_totals)
    if not sorted_days:
        return MeterStatistics()

    # Exclude the trailing day if it is still in progress (latest hour < 23).
    last_day = sorted_days[-1]
    complete_days = sorted_days[:-1] if daily_max_hour.get(last_day, -1) < 23 else sorted_days

    if not complete_days:
        return MeterStatistics()

    latest_complete_day = complete_days[-1]
    window_start = latest_complete_day - timedelta(days=window_days - 1)
    window_days_list = [d for d in complete_days if window_start <= d <= latest_complete_day]

    if not window_days_list:
        return MeterStatistics()

    all_values = [daily_totals[d] for d in window_days_list]
    weekday_values = [daily_totals[d] for d in window_days_list if d.weekday() < 5]
    weekend_values = [daily_totals[d] for d in window_days_list if d.weekday() >= 5]

    # Highest day in the window; break ties in favor of the most recent date.
    highest_day = window_days_list[0]
    highest_val = daily_totals[highest_day]
    for d in window_days_list[1:]:
        val = daily_totals[d]
        if val >= highest_val:
            highest_val = val
            highest_day = d

    return MeterStatistics(
        average_usage_weekday=(
            round(sum(weekday_values) / len(weekday_values), 2) if weekday_values else None
        ),
        average_usage_weekend=(
            round(sum(weekend_values) / len(weekend_values), 2) if weekend_values else None
        ),
        average_usage_all=round(sum(all_values) / len(all_values), 2),
        highest_usage_all=round(highest_val, 2),
        highest_usage_all_time=highest_day,
        latest_daily_usage=round(daily_totals[latest_complete_day], 2),
        latest_daily_date=latest_complete_day,
    )


def compute_usage_since_date(
    points: Iterable[UsagePoint],
    tz_name: str,
    since_date: date,
) -> float | None:
    """Sum usage strictly after `since_date` in the portal's local timezone."""
    normalized = normalize_usage_points(points)
    if not normalized:
        return None
    tz = ZoneInfo(tz_name)
    total = 0.0
    found = False
    for pt in normalized:
        if pt.timestamp_utc.astimezone(tz).date() > since_date:
            total += pt.usage
            found = True
    return round(total, 2) if found else 0.0
