"""DataUpdateCoordinator for MyMeter."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    UnitOfEnergy,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .api import MyMeterClient, meter_selection_id
from .const import (
    CONF_PORTAL_URL,
    CONF_SELECTED_METERS,
    CONF_TIMEZONE,
    CONF_UTILITY_NAME,
    CONF_WATER_COST,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_WATER_COST,
    DOMAIN,
    INITIAL_BACKFILL_DAYS,
    RECORDER_OVERLAP_DAYS,
    STATS_LOOKBACK_DAYS,
)
from .exceptions import CannotConnect, InvalidAuth
from .models import AccountBilling, MeasurementUnit, MeterData, MeterInfo, ServiceType
from .statistics import (
    compute_hourly_series,
    compute_meter_statistics,
    compute_usage_since_date,
    cost_per_native_unit,
    plan_incremental_upsert,
)

_LOGGER = logging.getLogger(__name__)

_EPOCH_START_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def ha_unit_for_measurement(unit: MeasurementUnit) -> str | None:
    """Map a `MeasurementUnit` to its Home Assistant unit constant."""
    return {
        MeasurementUnit.GALLONS: UnitOfVolume.GALLONS,
        MeasurementUnit.CENTUM_CUBIC_FEET: UnitOfVolume.CENTUM_CUBIC_FEET,
        MeasurementUnit.CUBIC_FEET: UnitOfVolume.CUBIC_FEET,
        MeasurementUnit.CUBIC_METERS: UnitOfVolume.CUBIC_METERS,
        MeasurementUnit.LITERS: UnitOfVolume.LITERS,
        MeasurementUnit.KWH: UnitOfEnergy.KILO_WATT_HOUR,
    }.get(unit)


def ha_unit_class_for_measurement(unit: MeasurementUnit) -> str | None:
    """Map a `MeasurementUnit` to its Home Assistant recorder `unit_class`."""
    if unit in (
        MeasurementUnit.GALLONS,
        MeasurementUnit.CENTUM_CUBIC_FEET,
        MeasurementUnit.CUBIC_FEET,
        MeasurementUnit.CUBIC_METERS,
        MeasurementUnit.LITERS,
    ):
        return VolumeConverter.UNIT_CLASS
    if unit == MeasurementUnit.KWH:
        return EnergyConverter.UNIT_CLASS
    return None


class MyMeterCoordinator(DataUpdateCoordinator[dict[str, MeterData]]):
    """Coordinate fetching MyMeter usage/billing data and updating Recorder statistics."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, *, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=DEFAULT_UPDATE_INTERVAL,
        )
        self.tz_name: str = entry.data.get(CONF_TIMEZONE) or hass.config.time_zone or "UTC"
        self.water_cost: float = float(entry.options.get(CONF_WATER_COST, DEFAULT_WATER_COST))
        self.utility_name: str = str(entry.data.get(CONF_UTILITY_NAME) or "MyMeter")
        raw_selected = entry.data.get(CONF_SELECTED_METERS)
        self._selected_meters: set[str] | None = set(raw_selected) if raw_selected else None

        # Use a dedicated ClientSession (isolated CookieJar) per config entry so
        # multiple MyMeter accounts never collide on session cookies.
        session = async_create_clientsession(hass)
        self.api = MyMeterClient(
            session=session,
            portal_url=entry.data[CONF_PORTAL_URL],
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            tz_name=self.tz_name,
        )

    def meter_key(self, meter: MeterInfo) -> str:
        """Return a stable unique key for a meter."""
        return f"{self.api.portal_slug}_{meter.meter_id}_{meter.service_type.value}".lower()

    def usage_statistic_id(self, meter: MeterInfo) -> str:
        """Return the external Recorder statistic ID for hourly consumption."""
        return f"{DOMAIN}:{self.meter_key(meter)}_hourly_usage"

    def cost_statistic_id(self, meter: MeterInfo) -> str:
        """Return the external Recorder statistic ID for hourly cost."""
        return f"{DOMAIN}:{self.meter_key(meter)}_hourly_cost"

    async def _async_get_anchor_sums(
        self,
        meter_stat_id: str,
        cost_stat_id: str,
        before_ts: datetime,
    ) -> tuple[float, float]:
        """Look up the latest recorded usage and cost sums strictly before `before_ts`.

        Uses `_EPOCH_START_UTC` as lower bound so even multi-week meter silence
        before the overlap window still finds the true preceding cumulative sum.
        """
        existing = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            _EPOCH_START_UTC,
            before_ts,
            {meter_stat_id, cost_stat_id},
            "hour",
            None,
            {"sum"},
        )

        before_epoch = before_ts.timestamp()

        def _latest_sum_before(stat_id: str) -> float:
            rows = existing.get(stat_id) or []
            prior = [row for row in rows if float(row["start"]) < before_epoch]
            if not prior:
                return 0.0
            prior.sort(key=lambda row: float(row["start"]))
            val = prior[-1].get("sum")
            return float(val) if val is not None else 0.0

        return _latest_sum_before(meter_stat_id), _latest_sum_before(cost_stat_id)

    async def _async_update_data(self) -> dict[str, MeterData]:
        """Fetch latest data from MyMeter, sync Recorder statistics, and compute stats."""
        try:
            await self.api.async_login(run_sync_actions=True)
            meters = await self.api.async_discover_meters()
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            raise UpdateFailed(str(err)) from err

        if self.api.utility_name:
            self.utility_name = self.api.utility_name

        if self._selected_meters is not None:
            meters = [m for m in meters if meter_selection_id(m) in self._selected_meters]

        if not meters:
            _LOGGER.warning("No supported meters discovered on MyMeter portal")
            return {}

        billing_by_account: dict[str, AccountBilling] = await self.api.async_get_billing()

        # Count meters per property so we know when property-level widgets match a single meter.
        meters_per_property: dict[str, int] = {}
        for meter in meters:
            meters_per_property[meter.property_id] = (
                meters_per_property.get(meter.property_id, 0) + 1
            )

        widget_since_bill_cache: dict[str, float | None] = {}
        tz = ZoneInfo(self.tz_name)
        today_local = datetime.now(tz).date()
        results: dict[str, MeterData] = {}

        for meter in meters:
            key = self.meter_key(meter)
            meter_stat_id = self.usage_statistic_id(meter)
            cost_stat_id = self.cost_statistic_id(meter)

            last_stat = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, meter_stat_id, True, {"sum"}
            )

            last_recorded_ts: datetime | None = None
            last_recorded_sum: float | None = None
            if last_stat and last_stat.get(meter_stat_id):
                entry_stat = last_stat[meter_stat_id][0]
                last_recorded_ts = datetime.fromtimestamp(float(entry_stat["start"]), tz=UTC)
                raw_sum = entry_stat.get("sum")
                last_recorded_sum = float(raw_sum) if raw_sum is not None else 0.0

            if last_recorded_ts is None:
                start_date = today_local - timedelta(days=INITIAL_BACKFILL_DAYS)
            else:
                overlap_date = (
                    (last_recorded_ts - timedelta(days=RECORDER_OVERLAP_DAYS)).astimezone(tz).date()
                )
                stats_date = today_local - timedelta(days=STATS_LOOKBACK_DAYS)
                start_date = min(overlap_date, stats_date)

            try:
                detected_unit, points = await self.api.async_get_hourly_usage(
                    meter, start_date, today_local
                )
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except CannotConnect as err:
                raise UpdateFailed(str(err)) from err

            if detected_unit != MeasurementUnit.UNKNOWN:
                meter.unit = detected_unit

            plan = plan_incremental_upsert(
                points,
                last_recorded_ts=last_recorded_ts,
                overlap_days=RECORDER_OVERLAP_DAYS,
            )

            cumulative_usage: float | None = last_recorded_sum
            if plan.should_write:
                if plan.anchor_before_ts is not None:
                    anchor_usage, anchor_cost = await self._async_get_anchor_sums(
                        meter_stat_id, cost_stat_id, plan.anchor_before_ts
                    )
                else:
                    anchor_usage, anchor_cost = 0.0, 0.0

                unit_rate = (
                    cost_per_native_unit(self.water_cost, meter.unit)
                    if meter.service_type == ServiceType.WATER
                    else 0.0
                )
                series = compute_hourly_series(
                    plan.upsert_points,
                    anchor_usage_sum=anchor_usage,
                    anchor_cost_sum=anchor_cost,
                    cost_per_unit=unit_rate,
                )

                if series:
                    ha_unit = ha_unit_for_measurement(meter.unit)
                    unit_class = ha_unit_class_for_measurement(meter.unit)
                    display_prefix = (
                        f"{self.utility_name} {meter.service_type.title()} Meter "
                        f"{meter.meter_number}"
                    )

                    usage_metadata = StatisticMetaData(
                        has_sum=True,
                        mean_type=StatisticMeanType.NONE,
                        name=f"{display_prefix} Hourly Consumption",
                        source=DOMAIN,
                        statistic_id=meter_stat_id,
                        unit_class=unit_class,
                        unit_of_measurement=ha_unit,
                    )
                    cost_metadata = StatisticMetaData(
                        has_sum=True,
                        mean_type=StatisticMeanType.NONE,
                        name=f"{display_prefix} Hourly Cost",
                        source=DOMAIN,
                        statistic_id=cost_stat_id,
                        unit_class=None,
                        unit_of_measurement=None,
                    )

                    usage_stats = [
                        StatisticData(
                            start=item.timestamp_utc,
                            state=item.usage,
                            sum=item.usage_sum,
                        )
                        for item in series
                    ]
                    cost_stats = [
                        StatisticData(
                            start=item.timestamp_utc,
                            state=item.cost,
                            sum=item.cost_sum,
                        )
                        for item in series
                    ]

                    async_add_external_statistics(self.hass, usage_metadata, usage_stats)
                    async_add_external_statistics(self.hass, cost_metadata, cost_stats)
                    cumulative_usage = series[-1].usage_sum

            stats = compute_meter_statistics(points, self.tz_name)
            billing = billing_by_account.get(meter.account_id)

            # Usage since last bill: prefer property widget for single-meter properties,
            # falling back to CSV summation since the last bill cycle end date.
            usage_since_last_bill: float | None = None
            if meters_per_property.get(meter.property_id, 0) == 1:
                if meter.property_id not in widget_since_bill_cache:
                    widget_since_bill_cache[
                        meter.property_id
                    ] = await self.api.async_get_widget_usage_since_bill(meter.property_id)
                usage_since_last_bill = widget_since_bill_cache[meter.property_id]

            if usage_since_last_bill is None and billing and billing.last_bill_end_date:
                usage_since_last_bill = compute_usage_since_date(
                    points, self.tz_name, billing.last_bill_end_date
                )

            if usage_since_last_bill is None:
                _LOGGER.warning(
                    "Could not determine usage since last bill for meter %s from widget or "
                    "billing history; resetting to None",
                    key,
                )

            results[key] = MeterData(
                meter=meter,
                cumulative_usage=cumulative_usage,
                statistics=stats,
                usage_since_last_bill=usage_since_last_bill,
                billing=billing,
                latest_point_utc=points[-1].timestamp_utc if points else last_recorded_ts,
                points_count=len(points),
            )

        return results
