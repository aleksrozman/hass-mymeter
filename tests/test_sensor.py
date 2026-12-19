"""Tests for MyMeter sensors, RestoreSensor monotonicity, translations, and diagnostics."""

from __future__ import annotations

import json
import struct
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.conftest import PORTAL_URL, TEST_PASSWORD, TEST_TZ, TEST_USER, ensure_ha_stubs

ensure_ha_stubs()

from homeassistant.components.sensor import SensorExtraStoredData  # noqa: E402
from homeassistant.config_entries import ConfigEntry  # noqa: E402
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfVolume  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402

from custom_components.mymeter.const import CONF_PORTAL_URL, CONF_TIMEZONE  # noqa: E402
from custom_components.mymeter.diagnostics import async_get_config_entry_diagnostics  # noqa: E402
from custom_components.mymeter.models import (  # noqa: E402
    AccountBilling,
    MeasurementUnit,
    MeterData,
    MeterInfo,
    MeterStatistics,
    ServiceType,
)
from custom_components.mymeter.sensor import (  # noqa: E402
    BILLING_SENSOR_DESCRIPTIONS,
    WATER_CUMULATIVE_DESCRIPTION,
    WATER_SENSOR_DESCRIPTIONS,
    MyMeterBillingSensor,
    MyMeterCumulativeWaterSensor,
    async_setup_entry,
)

INTEGRATION_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "mymeter"


def _make_meter_data(
    *,
    meter_id: str = "50001",
    meter_number: str = "10020030",
    unit: MeasurementUnit = MeasurementUnit.GALLONS,
    cumulative_usage: float = 1234.56,
    billing: AccountBilling | None = None,
) -> MeterData:
    return MeterData(
        meter=MeterInfo(
            meter_id=meter_id,
            meter_number=meter_number,
            label=f"Meter #{meter_number}",
            property_id="1001",
            property_name="Maple Residence",
            service_type=ServiceType.WATER,
            service_type_value="2",
            unit=unit,
            account_id=billing.account_id if billing else "",
            account_display_id=billing.account_display_id if billing else "",
        ),
        cumulative_usage=cumulative_usage,
        statistics=MeterStatistics(
            average_usage_weekday=55.25,
            average_usage_weekend=80.50,
            average_usage_all=62.40,
            highest_usage_all=190.00,
            highest_usage_all_time=date(2026, 12, 10),
            latest_daily_usage=48.10,
            latest_daily_date=date(2026, 12, 15),
        ),
        usage_since_last_bill=125.50,
        billing=billing,
    )


class TestSensorsAndDiagnostics:
    """Tests for sensor entity creation, modern naming, monotonicity, and diagnostics."""

    async def test_single_meter_with_billing_creates_12_entities_on_one_device(self) -> None:
        hass = HomeAssistant(currency="CAD")
        billing = AccountBilling(
            account_id="9990001-000123456",
            account_display_id="3456",
            current_balance=42.50,
            bill_due_date=date(2027, 1, 15),
            last_bill_usage=4000.0,
            last_bill_usage_unit=MeasurementUnit.GALLONS,
            last_bill_amount=42.50,
            last_bill_end_date=date(2026, 12, 15),
        )
        mdata = _make_meter_data(billing=billing)
        coordinator = SimpleNamespace(
            api=SimpleNamespace(portal_slug="mymeter_example_gov"),
            data={"k1": mdata},
        )
        entry = ConfigEntry()
        entry.runtime_data = coordinator

        added: list[Any] = []
        await async_setup_entry(hass, entry, added.extend)

        assert len(added) == 12
        assert all(ent.has_entity_name is True for ent in added)

        # All 12 entities share the single meter device
        device_ids = {next(iter(ent.device_info["identifiers"])) for ent in added}
        assert len(device_ids) == 1

        # Verify dynamic currency (CAD) on billing monetary sensors
        balance_sensor = next(e for e in added if e.entity_description.key == "current_balance")
        assert isinstance(balance_sensor, MyMeterBillingSensor)
        assert balance_sensor.native_value == 42.50
        assert balance_sensor.native_unit_of_measurement == "CAD"

    async def test_multi_meter_account_creates_shared_billing_device_without_duplication(
        self,
    ) -> None:
        hass = HomeAssistant(currency="USD")
        billing = AccountBilling(
            account_id="9990001-000123456",
            account_display_id="3456",
            current_balance=88.00,
        )
        m1 = _make_meter_data(meter_id="50001", meter_number="10020030", billing=billing)
        m2 = _make_meter_data(
            meter_id="50002",
            meter_number="10020031",
            unit=MeasurementUnit.CENTUM_CUBIC_FEET,
            billing=billing,
        )
        coordinator = SimpleNamespace(
            api=SimpleNamespace(portal_slug="mymeter_example_gov"),
            utility_name="Example Public Works",
            data={"k1": m1, "k2": m2},
        )
        entry = ConfigEntry()
        entry.runtime_data = coordinator

        added: list[Any] = []
        await async_setup_entry(hass, entry, added.extend)

        # 8 sensors per meter (16) + 4 shared billing sensors (not duplicated!) = 20
        assert len(added) == 20
        billing_sensors = [e for e in added if isinstance(e, MyMeterBillingSensor)]
        assert len(billing_sensors) == 4
        assert billing_sensors[0].device_info["name"] == "Example Public Works Account 3456"
        assert billing_sensors[0].device_info["manufacturer"] == "Example Public Works"

        # Second meter uses dynamically detected CCF unit
        m2_reading = next(
            e
            for e in added
            if isinstance(e, MyMeterCumulativeWaterSensor) and "50002" in (e.unique_id or "")
        )
        assert m2_reading.native_unit_of_measurement == UnitOfVolume.CENTUM_CUBIC_FEET

    async def test_no_billing_omits_billing_sensors(self) -> None:
        hass = HomeAssistant()
        mdata = _make_meter_data(billing=None)
        coordinator = SimpleNamespace(
            api=SimpleNamespace(portal_slug="mymeter_example_gov"),
            data={"k1": mdata},
        )
        entry = ConfigEntry()
        entry.runtime_data = coordinator

        added: list[Any] = []
        await async_setup_entry(hass, entry, added.extend)
        assert len(added) == 8
        assert not any(isinstance(e, MyMeterBillingSensor) for e in added)

    async def test_restore_sensor_clamps_downward_revision_monotonically(self) -> None:
        mdata = _make_meter_data(cumulative_usage=1000.0)
        coordinator = SimpleNamespace(
            api=SimpleNamespace(portal_slug="mymeter_example_gov"),
            data={"k1": mdata},
        )
        sensor = MyMeterCumulativeWaterSensor(
            coordinator=coordinator,  # type: ignore[arg-type]
            description=WATER_CUMULATIVE_DESCRIPTION,
            meter_key="k1",
            device_info={"identifiers": {("mymeter", "dev1")}},  # type: ignore[arg-type]
            device_id="dev1",
        )
        # Simulate restoring 1010.0 from before restart
        sensor._restored_data = SensorExtraStoredData(native_value=1010.0)
        await sensor.async_added_to_hass()

        # Utility revised an estimate downward to 1000.0 -> clamped to 1010.0 (no false reset!)
        assert sensor.native_value == 1010.0

        # Once cumulative usage catches up and surpasses 1010.0, sensor resumes rising
        mdata.cumulative_usage = 1025.75
        assert sensor.native_value == 1025.75

    def test_all_translation_keys_exist_in_strings_and_en_json(self) -> None:
        expected_keys = {
            WATER_CUMULATIVE_DESCRIPTION.translation_key,
            *(d.translation_key for d in WATER_SENSOR_DESCRIPTIONS),
            *(d.translation_key for d in BILLING_SENSOR_DESCRIPTIONS),
        }
        for rel in ("strings.json", "translations/en.json"):
            raw = (INTEGRATION_DIR / rel).read_text(encoding="utf-8")
            assert "http://" not in raw.lower(), f"Literal http:// URL found in {rel}"
            assert "https://" not in raw.lower(), f"Literal https:// URL found in {rel}"
            content = json.loads(raw)
            sensor_keys = set(content["entity"]["sensor"].keys())
            assert expected_keys <= sensor_keys, f"Missing keys in {rel}"

    def test_brand_assets_meet_home_assistant_spec(self) -> None:
        """Verify HA 2026.3+ local brand/ PNG filenames, RGBA mode, and dimensions."""
        brand_dir = INTEGRATION_DIR / "brand"

        def _png_info(path: Path) -> tuple[int, int, int]:
            raw = path.read_bytes()
            assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} is not a valid PNG"
            width, height, _bit_depth, color_type = struct.unpack(">IIBB", raw[16:26])
            return width, height, color_type

        for name, expected_size in (
            ("icon.png", 256),
            ("dark_icon.png", 256),
            ("icon@2x.png", 512),
            ("dark_icon@2x.png", 512),
        ):
            w, h, color_type = _png_info(brand_dir / name)
            assert (w, h) == (expected_size, expected_size), f"{name}: unexpected {w}x{h}"
            assert color_type == 6, f"{name}: expected RGBA PNG (color_type=6)"

        for base_name in ("logo", "dark_logo"):
            w1, h1, ct1 = _png_info(brand_dir / f"{base_name}.png")
            w2, h2, ct2 = _png_info(brand_dir / f"{base_name}@2x.png")
            assert ct1 == 6
            assert ct2 == 6
            assert 128 <= min(w1, h1) <= 256
            assert 256 <= min(w2, h2) <= 512
            assert (w2, h2) == (w1 * 2, h1 * 2)

    def test_manifest_has_categories_and_hassfest_key_order(self) -> None:
        manifest = json.loads((INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8"))
        keys = list(manifest.keys())
        assert keys[:2] == ["domain", "name"]
        assert keys[2:] == sorted(keys[2:])
        assert isinstance(manifest.get("categories"), list)
        assert len(manifest["categories"]) >= 1

    async def test_diagnostics_redacts_sensitive_fields(self) -> None:
        hass = HomeAssistant()
        billing = AccountBilling(
            account_id="9990001-000123456",
            account_display_id="3456",
            current_balance=42.50,
        )
        mdata = _make_meter_data(billing=billing)
        coordinator = SimpleNamespace(
            last_update_success=True,
            tz_name=TEST_TZ,
            water_cost=8.0,
            data={"k1": mdata},
        )
        entry = ConfigEntry(
            title="mymeter.example-utility.gov",
            data={
                CONF_PORTAL_URL: PORTAL_URL,
                CONF_USERNAME: TEST_USER,
                CONF_PASSWORD: TEST_PASSWORD,
                CONF_TIMEZONE: TEST_TZ,
            },
            options={},
        )
        entry.runtime_data = coordinator

        diag = await async_get_config_entry_diagnostics(hass, entry)
        serialized = json.dumps(diag)
        assert TEST_PASSWORD not in serialized
        assert TEST_USER not in serialized
        assert "9990001-000123456" not in serialized
        assert "10020030" not in serialized
        assert PORTAL_URL not in serialized
        assert diag["entry"]["data"][CONF_PASSWORD] == "**REDACTED**"
