"""Coordinator tests verifying backfill, overwrite idempotency, revisions, and error handling."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import PORTAL_URL, TEST_PASSWORD, TEST_TZ, TEST_USER, ensure_ha_stubs

ensure_ha_stubs()

from homeassistant.config_entries import ConfigEntry  # noqa: E402
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402
from homeassistant.helpers.update_coordinator import UpdateFailed  # noqa: E402

from custom_components.mymeter.api import meter_selection_id  # noqa: E402
from custom_components.mymeter.const import (  # noqa: E402
    CONF_PORTAL_URL,
    CONF_SELECTED_METERS,
    CONF_TIMEZONE,
    CONF_UTILITY_NAME,
    CONF_WATER_COST,
)
from custom_components.mymeter.coordinator import MyMeterCoordinator  # noqa: E402
from custom_components.mymeter.exceptions import CannotConnect, InvalidAuth  # noqa: E402
from custom_components.mymeter.models import (  # noqa: E402
    AccountBilling,
    MeasurementUnit,
    MeterInfo,
    ServiceType,
    UsagePoint,
)


class _FakeRecorderDB:
    """In-memory faithful simulation of Home Assistant Recorder external statistics."""

    def __init__(self) -> None:
        # stat_id -> {epoch_start: {"start": epoch_start, "state": ..., "sum": ...}}
        self.rows: dict[str, dict[float, dict[str, Any]]] = {}
        self.metadata: dict[str, Any] = {}
        self.write_calls: int = 0

    async def async_add_executor_job(self, func: Any, *args: Any) -> Any:
        return func(*args)

    def get_last_statistics(
        self,
        hass: Any,
        number_of_stats: int,
        statistic_id: str,
        convert_units: bool,
        types: set[str],
    ) -> dict[str, list[dict[str, Any]]]:
        bucket = self.rows.get(statistic_id)
        if not bucket:
            return {}
        latest = sorted(bucket.values(), key=lambda r: r["start"])[-number_of_stats:]
        return {statistic_id: list(reversed(latest))}

    def statistics_during_period(
        self,
        hass: Any,
        start_time: datetime,
        end_time: datetime | None,
        statistic_ids: set[str],
        period: str,
        units: Any,
        types: set[str],
    ) -> dict[str, list[dict[str, Any]]]:
        start_ts = start_time.timestamp()
        end_ts = end_time.timestamp() if end_time else float("inf")
        result: dict[str, list[dict[str, Any]]] = {}
        for stat_id in statistic_ids:
            bucket = self.rows.get(stat_id, {})
            matched = [row for ts, row in sorted(bucket.items()) if start_ts <= ts < end_ts]
            if matched:
                result[stat_id] = matched
        return result

    def async_add_external_statistics(
        self, hass: Any, metadata: Any, statistics: list[Any]
    ) -> None:
        self.write_calls += 1
        stat_id = metadata.statistic_id
        self.metadata[stat_id] = metadata
        bucket = self.rows.setdefault(stat_id, {})
        for item in statistics:
            ts = item.start.timestamp()
            # Overwrite in place — exact Home Assistant Recorder semantics
            bucket[ts] = {"start": ts, "state": item.state, "sum": item.sum}


def _sample_meter() -> MeterInfo:
    return MeterInfo(
        meter_id="50001",
        meter_number="10020030",
        label="Meter #10020030",
        property_id="1001",
        property_name="Maple Residence",
        service_type=ServiceType.WATER,
        service_type_value="2",
        unit=MeasurementUnit.GALLONS,
        account_id="9990001-000123456",
        account_display_id="3456",
    )


def _hourly_points(start_utc: datetime, hours: int, per_hour: float = 2.0) -> list[UsagePoint]:
    return [
        UsagePoint(timestamp_utc=start_utc + timedelta(hours=h), usage=per_hour)
        for h in range(hours)
    ]


def _make_coordinator(water_cost: float = 10.0) -> tuple[MyMeterCoordinator, _FakeRecorderDB]:
    hass = HomeAssistant()
    entry = ConfigEntry(
        data={
            CONF_PORTAL_URL: PORTAL_URL,
            CONF_USERNAME: TEST_USER,
            CONF_PASSWORD: TEST_PASSWORD,
            CONF_TIMEZONE: TEST_TZ,
        },
        options={CONF_WATER_COST: water_cost},
    )
    return MyMeterCoordinator(hass, entry=entry), _FakeRecorderDB()


class TestMyMeterCoordinator:
    """End-to-end coordinator tests with an in-memory Recorder database."""

    async def test_backfill_and_repeated_refresh_never_double_counts(self) -> None:
        coordinator, db = _make_coordinator(water_cost=10.0)
        meter = _sample_meter()
        base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        initial_points = _hourly_points(base, hours=24 * 12, per_hour=2.0)  # 576.0 gal

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[meter])  # type: ignore[method-assign]
        coordinator.api.async_get_billing = AsyncMock(return_value={})  # type: ignore[method-assign]
        coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=48.0)  # type: ignore[method-assign]
        coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
            return_value=(MeasurementUnit.GALLONS, initial_points)
        )

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            # 1) Initial backfill
            data1 = await coordinator._async_update_data()
            key = coordinator.meter_key(meter)
            assert data1[key].cumulative_usage == 576.0

            # 2) Repeated identical refresh -> MUST stay 576.0 (zero double counting)
            data2 = await coordinator._async_update_data()
            assert data2[key].cumulative_usage == 576.0

            # 3) Revise an hour 2 days back (+10 gal) AND add 2 new hours (+4 gal)
            revised_points = list(initial_points)
            rev_idx = len(revised_points) - 48
            revised_points[rev_idx] = UsagePoint(revised_points[rev_idx].timestamp_utc, 12.0)
            last_ts = revised_points[-1].timestamp_utc
            revised_points.append(UsagePoint(last_ts + timedelta(hours=1), 2.0))
            revised_points.append(UsagePoint(last_ts + timedelta(hours=2), 2.0))
            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, revised_points)
            )

            data3 = await coordinator._async_update_data()
            # 576.0 + 10.0 (revision delta) + 4.0 (2 new hours) = 590.0
            assert data3[key].cumulative_usage == 590.0

    async def test_truncated_response_aborts_write_safely(self) -> None:
        coordinator, db = _make_coordinator(water_cost=5.0)
        meter = _sample_meter()
        base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        full_points = _hourly_points(base, hours=24 * 10, per_hour=1.0)  # 240 gal
        truncated_points = full_points[:-48]  # portal glitch returns older slice

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[meter])  # type: ignore[method-assign]
        coordinator.api.async_get_billing = AsyncMock(return_value={})  # type: ignore[method-assign]
        coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=None)  # type: ignore[method-assign]

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, full_points)
            )
            await coordinator._async_update_data()
            writes_after_backfill = db.write_calls

            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, truncated_points)
            )
            data = await coordinator._async_update_data()
            # No recorder writes should occur; cumulative stays at last recorded 240.0
            assert db.write_calls == writes_after_backfill
            assert data[coordinator.meter_key(meter)].cumulative_usage == 240.0

    async def test_multi_week_silence_gap_finds_true_anchor(self) -> None:
        """If meter was silent for 20 days before overlap, anchor query must still find prior sum."""
        coordinator, db = _make_coordinator(water_cost=10.0)
        meter = _sample_meter()
        old_start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
        old_pts = _hourly_points(old_start, hours=24, per_hour=5.0)  # 120 gal on Nov 1

        new_start = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
        new_pts = _hourly_points(new_start, hours=24, per_hour=1.0)  # 24 gal on Dec 10

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[meter])  # type: ignore[method-assign]
        coordinator.api.async_get_billing = AsyncMock(return_value={})  # type: ignore[method-assign]
        coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=None)  # type: ignore[method-assign]

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, old_pts)
            )
            await coordinator._async_update_data()

            # Now portal returns only Dec 10 (after 39-day gap)
            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, new_pts)
            )
            data = await coordinator._async_update_data()
            # Must anchor to 120.0 + 24.0 = 144.0 (NOT reset to 24.0!)
            assert data[coordinator.meter_key(meter)].cumulative_usage == 144.0

    async def test_cost_rate_change_only_applies_to_newly_written_window(self) -> None:
        coordinator, db = _make_coordinator(water_cost=5.0)
        meter = _sample_meter()
        base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        pts = _hourly_points(base, hours=24 * 10, per_hour=10.0)  # 2400 gal => $12.00 at $5/1000gal

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[meter])  # type: ignore[method-assign]
        coordinator.api.async_get_billing = AsyncMock(return_value={})  # type: ignore[method-assign]
        coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=None)  # type: ignore[method-assign]

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, pts)
            )
            await coordinator._async_update_data()

            # Change water_cost to $10/1000gal and add 10 new hours (100 gal)
            coordinator.water_cost = 10.0
            last_ts = pts[-1].timestamp_utc
            more_pts = pts + _hourly_points(last_ts + timedelta(hours=1), hours=10, per_hour=10.0)
            coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
                return_value=(MeasurementUnit.GALLONS, more_pts)
            )
            await coordinator._async_update_data()

            cost_id = coordinator.cost_statistic_id(meter)
            latest_cost_row = sorted(db.rows[cost_id].values(), key=lambda r: r["start"])[-1]
            # First ~3 days stayed anchored at $5/1000gal, NOT retroactively rewritten to $10/1000gal
            assert latest_cost_row["sum"] < 25.0

    async def test_auth_error_triggers_reauth_and_connect_error_raises_update_failed(self) -> None:
        coordinator, _ = _make_coordinator()
        coordinator.api.async_login = AsyncMock(side_effect=InvalidAuth("bad creds"))  # type: ignore[method-assign]
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

        coordinator.api.async_login = AsyncMock(side_effect=CannotConnect("timeout"))  # type: ignore[method-assign]
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_usage_since_last_bill_falls_back_to_csv_when_widget_absent(self) -> None:
        coordinator, db = _make_coordinator()
        meter = _sample_meter()
        billing = AccountBilling(
            account_id=meter.account_id,
            account_display_id="3456",
            current_balance=42.50,
            last_bill_end_date=date(2026, 12, 10),
        )
        # 24h on Dec 10 (ignored) + 24h on Dec 11 (48.0 gal counted)
        pts = _hourly_points(datetime(2026, 12, 10, 6, 0, tzinfo=UTC), 48, per_hour=2.0)

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[meter])  # type: ignore[method-assign]
        coordinator.api.async_get_billing = AsyncMock(return_value={meter.account_id: billing})  # type: ignore[method-assign]
        coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=None)  # type: ignore[method-assign]
        coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
            return_value=(MeasurementUnit.GALLONS, pts)
        )

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            data = await coordinator._async_update_data()
            assert data[coordinator.meter_key(meter)].usage_since_last_bill == 48.0

    async def test_coordinator_filters_selected_meters_and_uses_utility_name(self) -> None:
        m1 = _sample_meter()
        m2 = MeterInfo(
            meter_id="50002",
            meter_number="20030040",
            label="Meter #20030040",
            property_id="1002",
            property_name="Oak Cottage",
            service_type=ServiceType.WATER,
            service_type_value="2",
            unit=MeasurementUnit.GALLONS,
        )
        hass = HomeAssistant()
        entry = ConfigEntry(
            data={
                CONF_PORTAL_URL: PORTAL_URL,
                CONF_USERNAME: TEST_USER,
                CONF_PASSWORD: TEST_PASSWORD,
                CONF_TIMEZONE: TEST_TZ,
                CONF_UTILITY_NAME: "Example Public Works",
                CONF_SELECTED_METERS: [meter_selection_id(m1)],
            },
            options={CONF_WATER_COST: 0.0},
        )
        coordinator = MyMeterCoordinator(hass, entry=entry)
        db = _FakeRecorderDB()
        pts = _hourly_points(datetime(2026, 12, 10, 6, 0, tzinfo=UTC), 24, per_hour=1.0)

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[m1, m2])  # type: ignore[method-assign]
        coordinator.api.async_get_billing = AsyncMock(return_value={})  # type: ignore[method-assign]
        coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=None)  # type: ignore[method-assign]
        coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
            return_value=(MeasurementUnit.GALLONS, pts)
        )

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            data = await coordinator._async_update_data()

        assert list(data.keys()) == [coordinator.meter_key(m1)]
        stat_meta = db.metadata[coordinator.usage_statistic_id(m1)]
        assert stat_meta.name == "Example Public Works Water Meter 10020030 Hourly Consumption"

    async def test_missing_widget_and_billing_resets_to_none_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coordinator, db = _make_coordinator()
        meter = _sample_meter()
        pts = _hourly_points(datetime(2026, 12, 10, 6, 0, tzinfo=UTC), 24, per_hour=1.0)
        billing = AccountBilling(
            account_id=meter.account_id,
            account_display_id="3456",
            current_balance=42.50,
            last_bill_end_date=date(2026, 12, 10),
        )

        coordinator.api.async_login = AsyncMock()  # type: ignore[method-assign]
        coordinator.api.async_discover_meters = AsyncMock(return_value=[meter])  # type: ignore[method-assign]
        coordinator.api.async_get_hourly_usage = AsyncMock(  # type: ignore[method-assign]
            return_value=(MeasurementUnit.GALLONS, pts)
        )

        with (
            patch("custom_components.mymeter.coordinator.get_instance", return_value=db),
            patch(
                "custom_components.mymeter.coordinator.get_last_statistics",
                side_effect=db.get_last_statistics,
            ),
            patch(
                "custom_components.mymeter.coordinator.statistics_during_period",
                side_effect=db.statistics_during_period,
            ),
            patch(
                "custom_components.mymeter.coordinator.async_add_external_statistics",
                side_effect=db.async_add_external_statistics,
            ),
        ):
            # First refresh: widget + billing populated
            coordinator.api.async_get_billing = AsyncMock(  # type: ignore[method-assign]
                return_value={meter.account_id: billing}
            )
            coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=125.5)  # type: ignore[method-assign]
            data1 = await coordinator._async_update_data()
            key = coordinator.meter_key(meter)
            assert data1[key].usage_since_last_bill == 125.5
            assert data1[key].billing is not None

            # Second refresh: non-CSV widget & billing disappear -> reset to None & warn
            coordinator.api.async_get_billing = AsyncMock(return_value={})  # type: ignore[method-assign]
            coordinator.api.async_get_widget_usage_since_bill = AsyncMock(return_value=None)  # type: ignore[method-assign]
            with caplog.at_level(logging.WARNING):
                data2 = await coordinator._async_update_data()

            assert data2[key].usage_since_last_bill is None
            assert data2[key].billing is None
            assert any(
                "usage since last bill" in rec.getMessage().lower()
                for rec in caplog.records
                if rec.levelno == logging.WARNING
            )
