"""Unit tests for pure 30-day statistics and anti-double-counting math."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.mymeter.models import MeasurementUnit, UsagePoint
from custom_components.mymeter.statistics import (
    compute_hourly_series,
    compute_meter_statistics,
    compute_usage_since_date,
    cost_per_native_unit,
    normalize_usage_points,
    plan_incremental_upsert,
)


def _make_full_day_points(
    day: date, total_gal: float, tz_name: str = "America/Chicago"
) -> list[UsagePoint]:
    """Generate 24 hourly points (0..23 local) summing to `total_gal`."""
    tz = ZoneInfo(tz_name)
    per_hour = total_gal / 24.0
    return [
        UsagePoint(
            timestamp_utc=datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz).astimezone(
                UTC
            ),
            usage=per_hour,
        )
        for hour in range(24)
    ]


class TestNormalizationAndUpsertPlan:
    """Tests for deduplication, negative clamping, and anti-double-counting plans."""

    def test_normalize_deduplicates_keep_last_and_clamps_negative(self) -> None:
        t0 = datetime(2026, 12, 10, 6, 15, tzinfo=UTC)
        t1 = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
        pts = [
            UsagePoint(t0, 5.0),
            UsagePoint(t0, 8.0),  # same hour -> must overwrite to 8.0, not 13.0
            UsagePoint(t1, -3.0),  # negative -> clamped to 0.0
        ]
        norm = normalize_usage_points(pts)
        assert len(norm) == 2
        assert norm[0] == UsagePoint(datetime(2026, 12, 10, 6, 0, tzinfo=UTC), 8.0)
        assert norm[1] == UsagePoint(t1, 0.0)

    def test_plan_initial_backfill(self) -> None:
        pts = _make_full_day_points(date(2026, 12, 10), 24.0)
        plan = plan_incremental_upsert(pts, last_recorded_ts=None, overlap_days=7)
        assert plan.should_write is True
        assert plan.reason == "initial_backfill"
        assert plan.anchor_before_ts is None
        assert len(plan.upsert_points) == 24

    def test_plan_incremental_overwrite_and_zero_drift(self) -> None:
        # Build 15 days of hourly points (10 gal/day = 150 gal total)
        all_pts: list[UsagePoint] = []
        for offset in range(15):
            all_pts.extend(_make_full_day_points(date(2026, 12, 1) + timedelta(days=offset), 10.0))

        # Initial backfill
        init_plan = plan_incremental_upsert(all_pts, last_recorded_ts=None, overlap_days=7)
        init_series = compute_hourly_series(
            init_plan.upsert_points, anchor_usage_sum=0.0, anchor_cost_sum=0.0, cost_per_unit=0.01
        )
        assert abs(init_series[-1].usage_sum - 150.0) < 1e-4

        # Second identical refresh (7-day overlap) must produce ZERO drift
        last_ts = init_series[-1].timestamp_utc
        inc_plan = plan_incremental_upsert(all_pts, last_recorded_ts=last_ts, overlap_days=7)
        assert inc_plan.should_write is True
        assert inc_plan.anchor_before_ts is not None
        prior = [s for s in init_series if s.timestamp_utc < inc_plan.anchor_before_ts]
        anchor_u = prior[-1].usage_sum
        anchor_c = prior[-1].cost_sum

        inc_series = compute_hourly_series(
            inc_plan.upsert_points,
            anchor_usage_sum=anchor_u,
            anchor_cost_sum=anchor_c,
            cost_per_unit=0.01,
        )
        assert abs(inc_series[-1].usage_sum - init_series[-1].usage_sum) < 1e-6
        assert abs(inc_series[-1].cost_sum - init_series[-1].cost_sum) < 1e-6

    def test_plan_aborts_on_truncated_portal_response(self) -> None:
        pts = _make_full_day_points(date(2026, 12, 10), 24.0)
        # Recorder already has Dec 15; portal only returned up to Dec 10
        last_recorded = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
        plan = plan_incremental_upsert(pts, last_recorded_ts=last_recorded, overlap_days=7)
        assert plan.should_write is False
        assert plan.reason == "truncated_response"

    def test_cost_rate_change_does_not_retroactively_spike(self) -> None:
        pts = [
            UsagePoint(datetime(2026, 12, 15, 0, 0, tzinfo=UTC), 100.0),
            UsagePoint(datetime(2026, 12, 15, 1, 0, tzinfo=UTC), 100.0),
        ]
        # Prior anchor: 10,000 gal at old rate ($0.005/gal => $50.00)
        # New rate doubles to $0.010/gal -> new cost_sum should be $50.00 + $2.00 = $52.00
        # (NOT 10,200 * 0.010 = $102.00!)
        series = compute_hourly_series(
            pts,
            anchor_usage_sum=10000.0,
            anchor_cost_sum=50.0,
            cost_per_unit=cost_per_native_unit(10.0, MeasurementUnit.GALLONS),
        )
        assert series[-1].usage_sum == 10200.0
        assert series[-1].cost_sum == 52.0

    def test_cost_per_native_unit(self) -> None:
        assert cost_per_native_unit(0.0, MeasurementUnit.GALLONS) == 0.0
        assert cost_per_native_unit(8.0, MeasurementUnit.GALLONS) == 0.008
        assert cost_per_native_unit(8.0, MeasurementUnit.LITERS) == 0.008
        assert cost_per_native_unit(4.5, MeasurementUnit.CENTUM_CUBIC_FEET) == 4.5
        assert cost_per_native_unit(3.2, MeasurementUnit.CUBIC_METERS) == 3.2


class TestMeterStatistics:
    """Tests for 30-day weekday/weekend/overall averages, peaks, and partial days."""

    def test_30_day_stats_excludes_partial_trailing_day_and_breaks_ties_latest(self) -> None:
        tz = ZoneInfo("America/Chicago")
        points: list[UsagePoint] = []
        # 35 complete days starting Nov 10, 2026 through Dec 14, 2026:
        # Weekdays = 50 gal, Weekends = 100 gal, except Dec 1 and Dec 10 both tied at 200 gal!
        start = date(2026, 11, 10)
        for offset in range(35):
            day = start + timedelta(days=offset)
            if day in (date(2026, 12, 1), date(2026, 12, 10)):
                gal = 200.0
            elif day.weekday() < 5:
                gal = 50.0
            else:
                gal = 100.0
            points.extend(_make_full_day_points(day, gal))

        # Add a partial trailing day (Dec 15, only up to 10:00 AM -> 5 gal)
        for hour in range(11):
            points.append(
                UsagePoint(
                    timestamp_utc=datetime(2026, 12, 15, hour, 0, tzinfo=tz).astimezone(UTC),
                    usage=0.5,
                )
            )

        stats = compute_meter_statistics(points, "America/Chicago", window_days=30)
        # Latest complete day must be Dec 14 (NOT partial Dec 15!)
        assert stats.latest_daily_date == date(2026, 12, 14)
        assert stats.latest_daily_usage == 50.0
        # Highest usage must be 200.0, tie broken in favor of Dec 10 over Dec 1
        assert stats.highest_usage_all == 200.0
        assert stats.highest_usage_all_time == date(2026, 12, 10)
        # Weekend average = 100.0 (every weekend in window had 100 gal)
        assert stats.average_usage_weekend == 100.0
        assert stats.average_usage_weekday is not None
        assert stats.average_usage_all is not None

    def test_empty_or_single_partial_day_returns_empty_stats(self) -> None:
        assert compute_meter_statistics([], "America/Chicago").average_usage_all is None
        tz = ZoneInfo("America/Chicago")
        partial = [UsagePoint(datetime(2026, 12, 15, 8, 0, tzinfo=tz).astimezone(UTC), 12.0)]
        assert compute_meter_statistics(partial, "America/Chicago").average_usage_all is None

    def test_compute_usage_since_date(self) -> None:
        pts = _make_full_day_points(date(2026, 12, 15), 40.0) + _make_full_day_points(
            date(2026, 12, 16), 25.5
        )
        assert compute_usage_since_date(pts, "America/Chicago", date(2026, 12, 15)) == 25.5
