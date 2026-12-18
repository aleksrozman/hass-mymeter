"""Sensor platform for the MyMeter integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MyMeterCoordinator, ha_unit_for_measurement
from .models import AccountBilling, MeterData, ServiceType

if TYPE_CHECKING:
    from . import MyMeterConfigEntry


@dataclass(frozen=True, kw_only=True)
class MyMeterSensorEntityDescription(SensorEntityDescription):
    """Describes a MyMeter meter-level sensor entity."""

    value_fn: Callable[[MeterData], StateType | date]
    uses_meter_unit: bool = True


@dataclass(frozen=True, kw_only=True)
class MyMeterBillingEntityDescription(SensorEntityDescription):
    """Describes a MyMeter account-level billing sensor entity."""

    value_fn: Callable[[AccountBilling], StateType | date]
    uses_currency: bool = False
    uses_bill_unit: bool = False


WATER_CUMULATIVE_DESCRIPTION = MyMeterSensorEntityDescription(
    key="water_meter_reading",
    translation_key="water_meter_reading",
    device_class=SensorDeviceClass.WATER,
    state_class=SensorStateClass.TOTAL_INCREASING,
    suggested_display_precision=2,
    value_fn=lambda data: data.cumulative_usage,
)

WATER_SENSOR_DESCRIPTIONS: tuple[MyMeterSensorEntityDescription, ...] = (
    MyMeterSensorEntityDescription(
        key="average_usage_weekday",
        translation_key="average_usage_weekday",
        device_class=SensorDeviceClass.WATER,
        suggested_display_precision=2,
        value_fn=lambda data: data.statistics.average_usage_weekday,
    ),
    MyMeterSensorEntityDescription(
        key="average_usage_weekend",
        translation_key="average_usage_weekend",
        device_class=SensorDeviceClass.WATER,
        suggested_display_precision=2,
        value_fn=lambda data: data.statistics.average_usage_weekend,
    ),
    MyMeterSensorEntityDescription(
        key="average_usage_all",
        translation_key="average_usage_all",
        device_class=SensorDeviceClass.WATER,
        suggested_display_precision=2,
        value_fn=lambda data: data.statistics.average_usage_all,
    ),
    MyMeterSensorEntityDescription(
        key="highest_usage_all",
        translation_key="highest_usage_all",
        device_class=SensorDeviceClass.WATER,
        suggested_display_precision=2,
        value_fn=lambda data: data.statistics.highest_usage_all,
    ),
    MyMeterSensorEntityDescription(
        key="highest_usage_all_time",
        translation_key="highest_usage_all_time",
        device_class=SensorDeviceClass.DATE,
        uses_meter_unit=False,
        value_fn=lambda data: data.statistics.highest_usage_all_time,
    ),
    MyMeterSensorEntityDescription(
        key="latest_daily_usage",
        translation_key="latest_daily_usage",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.statistics.latest_daily_usage,
    ),
    MyMeterSensorEntityDescription(
        key="usage_since_last_bill",
        translation_key="usage_since_last_bill",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda data: data.usage_since_last_bill,
    ),
)

BILLING_SENSOR_DESCRIPTIONS: tuple[MyMeterBillingEntityDescription, ...] = (
    MyMeterBillingEntityDescription(
        key="current_balance",
        translation_key="current_balance",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        uses_currency=True,
        value_fn=lambda billing: billing.current_balance,
    ),
    MyMeterBillingEntityDescription(
        key="bill_due_date",
        translation_key="bill_due_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda billing: billing.bill_due_date,
    ),
    MyMeterBillingEntityDescription(
        key="last_bill_usage",
        translation_key="last_bill_usage",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        uses_bill_unit=True,
        value_fn=lambda billing: billing.last_bill_usage,
    ),
    MyMeterBillingEntityDescription(
        key="last_bill_amount",
        translation_key="last_bill_amount",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        uses_currency=True,
        value_fn=lambda billing: billing.last_bill_amount,
    ),
)


def _meter_device_info(
    portal_slug: str,
    meter_data: MeterData,
    *,
    utility_name: str = "MyMeter",
    via_account_device_id: str | None = None,
) -> tuple[str, DeviceInfo]:
    """Build device identifier and `DeviceInfo` for a meter."""
    meter = meter_data.meter
    device_id = f"{portal_slug}_{meter.meter_id}"
    info = DeviceInfo(
        identifiers={(DOMAIN, device_id)},
        name=f"{meter.service_type.title()} Meter {meter.meter_number}",
        manufacturer=utility_name,
        model=f"MyMeter ({meter.meter_number})",
        entry_type=DeviceEntryType.SERVICE,
    )
    if via_account_device_id is not None:
        info["via_device"] = (DOMAIN, via_account_device_id)
    return device_id, info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyMeterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MyMeter sensors from a config entry."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = []
    portal_slug = coordinator.api.portal_slug
    utility_name = getattr(coordinator, "utility_name", "MyMeter") or "MyMeter"

    # Group meters by billing account_id to decide single-meter vs multi-meter device layout.
    meters_by_account: dict[str, list[str]] = {}
    for meter_key, meter_data in coordinator.data.items():
        if meter_data.billing is not None:
            meters_by_account.setdefault(meter_data.billing.account_id, []).append(meter_key)

    created_billing_accounts: set[str] = set()

    for meter_key, meter_data in coordinator.data.items():
        meter = meter_data.meter
        billing = meter_data.billing
        is_multi_meter_account = (
            billing is not None and len(meters_by_account.get(billing.account_id, [])) > 1
        )
        account_device_id = (
            f"{portal_slug}_account_{billing.account_display_id}"
            if (is_multi_meter_account and billing is not None)
            else None
        )

        device_id, device_info = _meter_device_info(
            portal_slug,
            meter_data,
            utility_name=utility_name,
            via_account_device_id=account_device_id,
        )

        if meter.service_type == ServiceType.WATER:
            entities.append(
                MyMeterCumulativeWaterSensor(
                    coordinator=coordinator,
                    description=WATER_CUMULATIVE_DESCRIPTION,
                    meter_key=meter_key,
                    device_info=device_info,
                    device_id=device_id,
                )
            )
            for desc in WATER_SENSOR_DESCRIPTIONS:
                entities.append(
                    MyMeterSensor(
                        coordinator=coordinator,
                        description=desc,
                        meter_key=meter_key,
                        device_info=device_info,
                        device_id=device_id,
                    )
                )

        if billing is not None and billing.account_id not in created_billing_accounts:
            created_billing_accounts.add(billing.account_id)
            if is_multi_meter_account and account_device_id is not None:
                billing_device_id = account_device_id
                billing_device_info = DeviceInfo(
                    identifiers={(DOMAIN, billing_device_id)},
                    name=f"{utility_name} Account {billing.account_display_id}",
                    manufacturer=utility_name,
                    model="MyMeter Account",
                    entry_type=DeviceEntryType.SERVICE,
                )
            else:
                billing_device_id = device_id
                billing_device_info = device_info

            for b_desc in BILLING_SENSOR_DESCRIPTIONS:
                entities.append(
                    MyMeterBillingSensor(
                        coordinator=coordinator,
                        description=b_desc,
                        meter_key=meter_key,
                        device_info=billing_device_info,
                        device_id=billing_device_id,
                        currency=hass.config.currency,
                    )
                )

    async_add_entities(entities)


class MyMeterSensor(CoordinatorEntity[MyMeterCoordinator], SensorEntity):
    """Representation of a MyMeter meter-level sensor."""

    _attr_has_entity_name = True
    entity_description: MyMeterSensorEntityDescription

    def __init__(
        self,
        *,
        coordinator: MyMeterCoordinator,
        description: MyMeterSensorEntityDescription,
        meter_key: str,
        device_info: DeviceInfo,
        device_id: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._meter_key = meter_key
        self._attr_unique_id = f"{device_id}_{description.key}"
        self._attr_device_info = device_info

    @property
    def _meter_data(self) -> MeterData | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(self._meter_key)

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the dynamically detected unit of measurement for volume sensors."""
        if not self.entity_description.uses_meter_unit:
            return self.entity_description.native_unit_of_measurement
        data = self._meter_data
        if data is None:
            return None
        return ha_unit_for_measurement(data.meter.unit)

    @property
    def native_value(self) -> StateType | date:
        """Return the sensor value."""
        data = self._meter_data
        if data is None:
            return None
        return self.entity_description.value_fn(data)


class MyMeterCumulativeWaterSensor(MyMeterSensor, RestoreSensor):
    """Monotonic cumulative water meter reading backed by Recorder + RestoreSensor.

    Guards against tiny downward utility estimate revisions within the 7-day
    overlap window by clamping reported values monotonically, preventing false
    `TOTAL_INCREASING` reset spikes in Home Assistant.
    """

    def __init__(
        self,
        *,
        coordinator: MyMeterCoordinator,
        description: MyMeterSensorEntityDescription,
        meter_key: str,
        device_info: DeviceInfo,
        device_id: str,
    ) -> None:
        """Initialize the monotonic cumulative sensor."""
        super().__init__(
            coordinator=coordinator,
            description=description,
            meter_key=meter_key,
            device_info=device_info,
            device_id=device_id,
        )
        self._last_reported: float | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the last reported cumulative reading on Home Assistant startup."""
        await super().async_added_to_hass()
        last_data = await self.async_get_last_sensor_data()
        if last_data is not None and isinstance(last_data.native_value, (int, float)):
            self._last_reported = float(last_data.native_value)

    @property
    def native_value(self) -> StateType:
        """Return a strictly non-decreasing cumulative usage value."""
        data = self._meter_data
        if data is None or data.cumulative_usage is None:
            return self._last_reported
        current = round(float(data.cumulative_usage), 2)
        if self._last_reported is not None and current < self._last_reported:
            return self._last_reported
        self._last_reported = current
        return current


class MyMeterBillingSensor(CoordinatorEntity[MyMeterCoordinator], SensorEntity):
    """Representation of a MyMeter account-level billing sensor."""

    _attr_has_entity_name = True
    entity_description: MyMeterBillingEntityDescription

    def __init__(
        self,
        *,
        coordinator: MyMeterCoordinator,
        description: MyMeterBillingEntityDescription,
        meter_key: str,
        device_info: DeviceInfo,
        device_id: str,
        currency: str,
    ) -> None:
        """Initialize the billing sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._meter_key = meter_key
        self._currency = currency
        self._attr_unique_id = f"{device_id}_{description.key}"
        self._attr_device_info = device_info

    @property
    def _billing(self) -> AccountBilling | None:
        if self.coordinator.data is None:
            return None
        meter_data = self.coordinator.data.get(self._meter_key)
        return meter_data.billing if meter_data is not None else None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return currency or billing volume unit."""
        if self.entity_description.uses_currency:
            return self._currency
        if self.entity_description.uses_bill_unit:
            billing = self._billing
            if billing is not None:
                return ha_unit_for_measurement(billing.last_bill_usage_unit)
        return self.entity_description.native_unit_of_measurement

    @property
    def native_value(self) -> StateType | date:
        """Return the billing sensor value."""
        billing = self._billing
        if billing is None:
            return None
        return self.entity_description.value_fn(billing)
