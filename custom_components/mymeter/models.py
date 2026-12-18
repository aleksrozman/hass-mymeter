"""Typed data models for the MyMeter client and integration.

This module intentionally has zero Home Assistant imports so the client and
statistics engine can be executed and tested standalone in plain Python.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


class ServiceType(StrEnum):
    """Supported utility commodity/service types."""

    WATER = "water"
    ELECTRIC = "electric"
    GAS = "gas"
    UNSUPPORTED = "unsupported"


class MeasurementUnit(StrEnum):
    """Normalized measurement units parsed from MyMeter CSV exports."""

    GALLONS = "gal"
    CENTUM_CUBIC_FEET = "CCF"
    CUBIC_FEET = "ft³"
    CUBIC_METERS = "m³"
    LITERS = "L"
    KWH = "kWh"
    THERMS = "therm"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PropertyGroup:
    """A property (meter group) listed on the MyMeter dashboard."""

    property_id: str
    name: str
    address: str = ""
    is_current: bool = False


@dataclass(frozen=True, slots=True)
class UsagePoint:
    """A single interval usage reading normalized to top-of-hour UTC."""

    timestamp_utc: datetime
    usage: float


@dataclass(frozen=True, slots=True)
class CumulativePoint:
    """An hourly reading paired with monotonic cumulative consumption and cost."""

    timestamp_utc: datetime
    usage: float
    usage_sum: float
    cost: float
    cost_sum: float


@dataclass(frozen=True, slots=True)
class MeterStatistics:
    """Rolling 30-day usage statistics derived from complete local calendar days."""

    average_usage_weekday: float | None = None
    average_usage_weekend: float | None = None
    average_usage_all: float | None = None
    highest_usage_all: float | None = None
    highest_usage_all_time: date | None = None
    latest_daily_usage: float | None = None
    latest_daily_date: date | None = None


@dataclass(slots=True)
class AccountBilling:
    """Billing summary and most recent bill cycle for a utility account."""

    account_id: str
    account_display_id: str
    current_balance: float | None = None
    bill_due_date: date | None = None
    last_bill_usage: float | None = None
    last_bill_usage_unit: MeasurementUnit = MeasurementUnit.GALLONS
    last_bill_amount: float | None = None
    last_bill_end_date: date | None = None


@dataclass(slots=True)
class MeterInfo:
    """Metadata describing a discovered meter on a MyMeter portal."""

    meter_id: str
    meter_number: str
    label: str
    property_id: str
    property_name: str
    service_type: ServiceType
    service_type_value: str
    unit: MeasurementUnit = MeasurementUnit.GALLONS
    hourly_interval_value: str = "5"
    hourly_available: bool = True
    account_id: str = ""
    account_display_id: str = ""


@dataclass(slots=True)
class MeterData:
    """Aggregated data produced by a refresh cycle for a single meter."""

    meter: MeterInfo
    cumulative_usage: float | None = None
    statistics: MeterStatistics = field(default_factory=MeterStatistics)
    usage_since_last_bill: float | None = None
    billing: AccountBilling | None = None
    latest_point_utc: datetime | None = None
    points_count: int = 0
