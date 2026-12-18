"""Shared synthetic fixtures and lightweight Home Assistant shims for offline tests."""

from __future__ import annotations

import json
import sys
import types
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

# ---------------------------------------------------------------------------
# Synthetic, 100% PII-free MyMeter HTML / JSON / CSV fixtures
# ---------------------------------------------------------------------------

PORTAL_URL = "https://mymeter.example-utility.gov"
TEST_USER = "demo@example.com"
TEST_PASSWORD = "example-test-password"
TEST_TZ = "America/Chicago"

HOME_HTML = """<!doctype html>
<html>
<body>
  <div id="partner">
    <span class="partnerText">Example Public Works</span>
  </div>
  <input name="__RequestVerificationToken" type="hidden" value="TOKEN_HOME_123" />
  <div class="loginMain">
    <form method="POST" action="/Home/Login">
      <input id="LoginEmail" name="LoginEmail" type="text" />
      <input id="LoginPassword" name="LoginPassword" type="password" />
    </form>
  </div>
</body>
</html>"""

LOGIN_SUCCESS_LOGIN_ACTIONS = json.dumps(
    {
        "AjaxResults": [
            {
                "Identifier": None,
                "Action": "Redirect",
                "Value": f"{PORTAL_URL}/Integration/LoginActions",
            }
        ],
        "Data": None,
    }
)

LOGIN_SUCCESS_DIRECT_DASHBOARD = json.dumps(
    {
        "AjaxResults": [
            {
                "Identifier": None,
                "Action": "Redirect",
                "Value": f"{PORTAL_URL}/Dashboard",
            }
        ],
        "Data": None,
    }
)

LOGIN_INVALID_AUTH = json.dumps(
    {
        "AjaxResults": [],
        "Data": {"LoginErrorMessage": "Invalid email address or password"},
    }
)

LOGIN_SECRET_QUESTION = json.dumps(
    {
        "AjaxResults": [],
        "Data": {"SecretQuestionError": "Answer required"},
    }
)

LOGIN_PASSWORD_EXPIRED = json.dumps(
    {
        "AjaxResults": [],
        "Data": {"PasswordExpiredModalData": {"Expired": True}},
    }
)

LOGIN_ACTIONS_HTML = """<!doctype html>
<html>
<body>
  <input name="__RequestVerificationToken" type="hidden" value="TOKEN_LA_456" />
  <script>
    var actionCount = 3;
  </script>
</body>
</html>"""

LOGIN_ACTIONS_COMPLETE_JSON = json.dumps(
    {
        "AjaxResults": [
            {
                "Identifier": None,
                "Action": "Redirect",
                "Value": f"{PORTAL_URL}/Dashboard",
            }
        ],
        "Data": None,
    }
)

DASHBOARD_SINGLE_PROP_HTML = """<!doctype html>
<html>
<body>
  <input name="__RequestVerificationToken" type="hidden" value="TOKEN_DASH_789" />
  <div id="selectMeterGroup">
    <ul>
      <li data-property-type="Single Family" data-property-id="1001" class="current ">
        <div>
          <h2>Maple Residence</h2>
          <h4 class="property-address" title="100 MAIN ST, ANYTOWN, IL 60000">
            100 MAIN ST, ANYTOWN, IL 60000
          </h4>
        </div>
      </li>
    </ul>
  </div>
</body>
</html>"""

DASHBOARD_MULTI_PROP_HTML = """<!doctype html>
<html>
<body>
  <input name="__RequestVerificationToken" type="hidden" value="TOKEN_DASH_789" />
  <div id="selectMeterGroup">
    <ul>
      <li data-property-type="Single Family" data-property-id="1001" class="current ">
        <div>
          <h2>Maple Residence</h2>
          <h4 class="property-address" title="100 MAIN ST, ANYTOWN, IL 60000">100 MAIN ST</h4>
        </div>
      </li>
      <li data-property-type="Single Family" data-property-id="1002" class="">
        <div>
          <h2>Oak Cottage</h2>
          <h4 class="property-address" title="200 OAK AVE, ANYTOWN, IL 60000">200 OAK AVE</h4>
        </div>
      </li>
    </ul>
  </div>
</body>
</html>"""


def make_download_settings_json(
    *,
    token: str = "TOKEN_DL_999",
    meters: list[tuple[str, str]] | None = None,
    service_types: list[tuple[str, str, bool]] | None = None,
    unit: str = "gal",
) -> str:
    """Build a synthetic `/Usage/InitializeDownloadSettings` JSON response."""
    meters = meters or [("50001", "Meter #10020030 (WK1)")]
    service_types = service_types or [("2", "Water", True)]

    st_opts = "".join(
        f'<option {'selected="selected" ' if sel else ""}value="{val}">{label}</option>'
        for val, label, sel in service_types
    )
    meter_html = "".join(
        f'<input id="Meters_{i}__Value" name="Meters[{i}].Value" type="hidden" value="{mid}"/>'
        f'<input id="Meters_{i}__Selected" name="Meters[{i}].Selected" type="checkbox" value="true" checked="checked"/>'
        f'<label for="Meters_{i}__Selected">{label}</label>'
        for i, (mid, label) in enumerate(meters)
    )
    html = f"""
    <form id="downloadOptions" action="/Usage/Download" method="post">
      <select id="SelectedServiceType" name="SelectedServiceType">{st_opts}</select>
      {meter_html}
      <select id="SelectedInterval" name="SelectedInterval">
        <option selected="selected" value="5">Hourly</option>
        <option value="6">Daily</option>
        <option value="7">Billing</option>
      </select>
      <input dataname="{unit}" datatype="Consumption" name="ColumnOptions[6].Checked" type="checkbox" checked="checked" value="true"/>
      <input name="__RequestVerificationToken" type="hidden" value="{token}" />
    </form>"""
    return json.dumps(
        {
            "AjaxResults": [{"Identifier": "#ajaxContent", "Action": "Replace", "Value": html}],
            "Data": None,
        }
    )


MANAGE_ACCOUNTS_HTML = """<!doctype html>
<html>
<body>
  <input name="__RequestVerificationToken" type="hidden" value="TOKEN_MA_111" />
  <div class="AccountBalanceContainer" data-acct="9990001-000123456">
    <div class="summary">
      <div class="infoBlock">
        <div class="balance fs-4 fw-bold"><span>$42.50</span></div>
        <div class="balance fs-8 fw-bold"><span>Due 1/15/2027</span></div>
      </div>
    </div>
  </div>
</body>
</html>"""

TRANSACTIONS_JSON = json.dumps(
    {
        "AjaxResults": [
            {
                "Identifier": ".transaction-table",
                "Action": "Replace",
                "Value": """
                <table>
                  <thead>
                    <tr>
                      <th>Date</th><th>Type</th><th>Description</th>
                      <th>Usage</th><th>Ending</th><th>Due</th><th>Amount</th><th>Balance</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td>12/16/2026</td><td>Bill</td><td>Cycle Billing</td>
                      <td>4,000 gal</td><td>12/15/2026</td><td>1/15/2027</td><td>$42.50</td><td>$42.50</td>
                    </tr>
                    <tr>
                      <td>11/17/2026</td><td>Payment</td><td>Payment - Thank you</td>
                      <td></td><td></td><td></td><td>$38.00</td><td>$0.00</td>
                    </tr>
                  </tbody>
                </table>""",
            }
        ],
        "Data": None,
    }
)

WIDGET_OVERLAY_JSON = json.dumps(
    {
        "AjaxResults": [
            {
                "Identifier": "#WidgetOverlayContent",
                "Action": "Replace",
                "Value": """
                <div class="widgetCard">
                  <h5>Usage Since Last Bill</h5>
                  <div class="usageWidget">
                    <h2>125.5<span> gal</span></h2>
                    <div class="widgetDescription">Usage (since 12/15)</div>
                  </div>
                </div>""",
            }
        ],
        "Data": None,
    }
)


# ---------------------------------------------------------------------------
# Lightweight version-independent fake aiohttp.ClientSession for unit tests
# ---------------------------------------------------------------------------


@dataclass
class RecordedRequest:
    """An HTTP request captured by `FakeSession`."""

    method: str
    url: str
    data: Any = None
    headers: dict[str, str] | None = None


class _FakeResponse:
    """Async context manager mimicking `aiohttp.ClientResponse`."""

    def __init__(self, *, status: int = 200, url: str = "", body: str = "") -> None:
        self.status = status
        self.url = url
        self._body = body

    async def text(self, errors: str = "replace") -> str:
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class FakeSession:
    """Deterministic async HTTP session mock compatible with all aiohttp versions."""

    def __init__(self) -> None:
        self._routes: list[tuple[str, str, int, str, str | None, bool]] = []
        self.requests: list[RecordedRequest] = []

    def add(
        self,
        method: str,
        url: str,
        *,
        body: str = "",
        status: int = 200,
        final_url: str | None = None,
        repeat: bool = False,
    ) -> None:
        self._routes.append((method.upper(), url, status, body, final_url, repeat))

    def get(
        self,
        url: str,
        *,
        body: str = "",
        status: int = 200,
        final_url: str | None = None,
        repeat: bool = False,
    ) -> None:
        self.add("GET", url, body=body, status=status, final_url=final_url, repeat=repeat)

    def post(
        self,
        url: str,
        *,
        body: str = "",
        status: int = 200,
        final_url: str | None = None,
        repeat: bool = False,
    ) -> None:
        self.add("POST", url, body=body, status=status, final_url=final_url, repeat=repeat)

    def request(
        self,
        method: str,
        url: str,
        *,
        data: Any = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
    ) -> _FakeResponse:
        self.requests.append(
            RecordedRequest(method=method.upper(), url=url, data=data, headers=headers)
        )
        for idx, (r_method, r_url, r_status, r_body, r_final, r_repeat) in enumerate(self._routes):
            if r_method == method.upper() and r_url == url:
                if not r_repeat:
                    self._routes.pop(idx)
                return _FakeResponse(status=r_status, url=r_final or url, body=r_body)
        raise AssertionError(f"Unexpected request in FakeSession: {method} {url}")


# ---------------------------------------------------------------------------
# Lightweight Home Assistant shims (only installed if `homeassistant` is absent)
# ---------------------------------------------------------------------------


def ensure_ha_stubs() -> None:
    """Install minimal Home Assistant module shims when running in plain Python without HA."""
    if "homeassistant" in sys.modules:
        return
    try:
        import homeassistant  # noqa: F401

        return
    except ModuleNotFoundError:
        pass

    def _pkg(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = mod
        return mod

    def _mod(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        return mod

    _pkg("homeassistant")
    _pkg("homeassistant.components")
    _pkg("homeassistant.components.recorder")
    _pkg("homeassistant.components.sensor")
    _pkg("homeassistant.components.diagnostics")
    _pkg("homeassistant.helpers")
    _pkg("homeassistant.util")

    # homeassistant.const
    ha_const = _mod("homeassistant.const")
    ha_const.CONF_USERNAME = "username"
    ha_const.CONF_PASSWORD = "password"

    class Platform(StrEnum):
        SENSOR = "sensor"

    class UnitOfVolume(StrEnum):
        GALLONS = "gal"
        CENTUM_CUBIC_FEET = "CCF"
        CUBIC_FEET = "ft³"
        CUBIC_METERS = "m³"
        LITERS = "L"

    class UnitOfEnergy(StrEnum):
        KILO_WATT_HOUR = "kWh"

    ha_const.Platform = Platform
    ha_const.UnitOfVolume = UnitOfVolume
    ha_const.UnitOfEnergy = UnitOfEnergy

    # homeassistant.core
    ha_core = _mod("homeassistant.core")

    class HomeAssistant:
        def __init__(self, time_zone: str = "America/Chicago", currency: str = "USD") -> None:
            self.config = types.SimpleNamespace(time_zone=time_zone, currency=currency)
            self.config_entries = types.SimpleNamespace(
                async_get_entry=lambda entry_id: None,
                async_reload=None,
                async_forward_entry_setups=None,
                async_unload_platforms=None,
            )
            self.data: dict[str, Any] = {}

    def callback(func: Any) -> Any:
        return func

    ha_core.HomeAssistant = HomeAssistant
    ha_core.callback = callback

    # homeassistant.exceptions
    ha_exc = _mod("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        pass

    class ConfigEntryAuthFailed(HomeAssistantError):
        pass

    ha_exc.HomeAssistantError = HomeAssistantError
    ha_exc.ConfigEntryAuthFailed = ConfigEntryAuthFailed

    # homeassistant.config_entries
    ha_ce = _mod("homeassistant.config_entries")

    class ConfigEntry:
        def __init__(
            self,
            *,
            entry_id: str = "test_entry",
            title: str = "Test",
            data: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None,
            unique_id: str | None = None,
        ) -> None:
            self.entry_id = entry_id
            self.title = title
            self.data = data or {}
            self.options = options or {}
            self.unique_id = unique_id
            self.runtime_data: Any = None
            self._unload_callbacks: list[Any] = []

        def __class_getitem__(cls, item: Any) -> type:
            return cls

        def async_on_unload(self, cb: Any) -> None:
            self._unload_callbacks.append(cb)

        def add_update_listener(self, listener: Any) -> Any:
            return listener

    class AbortFlow(Exception):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    class ConfigFlow:
        def __init_subclass__(cls, domain: str = "", **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cls.domain = domain

        hass: Any = None
        context: dict[str, Any]
        _unique_id: str | None = None
        _existing_unique_ids: set[str]

        def __init__(self) -> None:
            self.context = {}
            self._existing_unique_ids = set()

        async def async_set_unique_id(self, unique_id: str) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self) -> None:
            if self._unique_id in self._existing_unique_ids:
                raise AbortFlow("already_configured")

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
            description_placeholders: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_create_entry(self, *, title: str, data: dict[str, Any]) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

        def async_update_reload_and_abort(
            self,
            entry: ConfigEntry,
            *,
            data_updates: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if data_updates:
                entry.data = {**entry.data, **data_updates}
            return {"type": "abort", "reason": "reauth_successful", "entry": entry}

    class OptionsFlow:
        config_entry: ConfigEntry

        def async_show_form(
            self, *, step_id: str, data_schema: Any = None, errors: dict[str, str] | None = None
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
            }

        def async_create_entry(self, *, title: str, data: dict[str, Any]) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

    ha_ce.ConfigEntry = ConfigEntry
    ha_ce.ConfigFlow = ConfigFlow
    ha_ce.ConfigFlowResult = dict[str, Any]
    ha_ce.OptionsFlow = OptionsFlow
    ha_ce.AbortFlow = AbortFlow

    # homeassistant.helpers.aiohttp_client
    ha_aio = _mod("homeassistant.helpers.aiohttp_client")
    ha_aio.async_create_clientsession = lambda hass: None

    # homeassistant.helpers.selector
    ha_sel = _mod("homeassistant.helpers.selector")

    class SelectSelectorMode(StrEnum):
        LIST = "list"
        DROPDOWN = "dropdown"

    def SelectOptionDict(*, value: str, label: str) -> dict[str, str]:
        return {"value": value, "label": label}

    @dataclass
    class SelectSelectorConfig:
        options: list[Any]
        multiple: bool = False
        mode: SelectSelectorMode = SelectSelectorMode.DROPDOWN

    class SelectSelector:
        def __init__(self, config: SelectSelectorConfig) -> None:
            self.config = config

        def __call__(self, value: Any) -> Any:
            return value

    ha_sel.SelectSelectorMode = SelectSelectorMode
    ha_sel.SelectOptionDict = SelectOptionDict
    ha_sel.SelectSelectorConfig = SelectSelectorConfig
    ha_sel.SelectSelector = SelectSelector

    # homeassistant.helpers.device_registry
    ha_dr = _mod("homeassistant.helpers.device_registry")

    class DeviceEntryType(StrEnum):
        SERVICE = "service"

    class DeviceInfo(dict[str, Any]):
        pass

    ha_dr.DeviceEntryType = DeviceEntryType
    ha_dr.DeviceInfo = DeviceInfo

    # homeassistant.helpers.entity_platform
    ha_ep = _mod("homeassistant.helpers.entity_platform")
    ha_ep.AddEntitiesCallback = Any

    # homeassistant.helpers.typing
    ha_typing = _mod("homeassistant.helpers.typing")
    ha_typing.StateType = str | int | float | None

    # homeassistant.helpers.update_coordinator
    ha_uc = _mod("homeassistant.helpers.update_coordinator")

    class UpdateFailed(Exception):
        pass

    class DataUpdateCoordinator:
        def __class_getitem__(cls, item: Any) -> type:
            return cls

        def __init__(
            self,
            hass: Any,
            logger: Any,
            *,
            name: str,
            update_interval: Any = None,
            config_entry: Any = None,
        ) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.config_entry = config_entry
            self.data: Any = None
            self.last_update_success = True

        async def async_config_entry_first_refresh(self) -> None:
            self.data = await self._async_update_data()

        async def _async_update_data(self) -> Any:
            raise NotImplementedError

    class CoordinatorEntity:
        def __class_getitem__(cls, item: Any) -> type:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

        async def async_added_to_hass(self) -> None:
            pass

    ha_uc.UpdateFailed = UpdateFailed
    ha_uc.DataUpdateCoordinator = DataUpdateCoordinator
    ha_uc.CoordinatorEntity = CoordinatorEntity

    # homeassistant.util.unit_conversion
    ha_conv = _mod("homeassistant.util.unit_conversion")

    class VolumeConverter:
        UNIT_CLASS = "volume"

    class EnergyConverter:
        UNIT_CLASS = "energy"

    ha_conv.VolumeConverter = VolumeConverter
    ha_conv.EnergyConverter = EnergyConverter

    # homeassistant.components.recorder
    ha_rec = sys.modules["homeassistant.components.recorder"]
    ha_rec.get_instance = lambda hass: None

    ha_rec_models = _mod("homeassistant.components.recorder.models")

    class StatisticMeanType:
        NONE = 0
        ARITHMETIC = 1

    @dataclass
    class StatisticData:
        start: datetime
        state: float | None = None
        sum: float | None = None

    @dataclass
    class StatisticMetaData:
        has_sum: bool
        mean_type: int
        name: str | None
        source: str
        statistic_id: str
        unit_class: str | None
        unit_of_measurement: str | None

    ha_rec_models.StatisticMeanType = StatisticMeanType
    ha_rec_models.StatisticData = StatisticData
    ha_rec_models.StatisticMetaData = StatisticMetaData

    ha_rec_stats = _mod("homeassistant.components.recorder.statistics")
    ha_rec_stats.async_add_external_statistics = lambda hass, meta, stats: None
    ha_rec_stats.get_last_statistics = lambda *args, **kwargs: {}
    ha_rec_stats.statistics_during_period = lambda *args, **kwargs: {}

    # homeassistant.components.sensor
    ha_sensor = sys.modules["homeassistant.components.sensor"]

    class SensorDeviceClass(StrEnum):
        WATER = "water"
        DATE = "date"
        MONETARY = "monetary"

    class SensorStateClass(StrEnum):
        TOTAL = "total"
        TOTAL_INCREASING = "total_increasing"
        MEASUREMENT = "measurement"

    @dataclass(frozen=True, kw_only=True)
    class SensorEntityDescription:
        key: str
        name: str | None = None
        translation_key: str | None = None
        device_class: SensorDeviceClass | None = None
        state_class: SensorStateClass | None = None
        native_unit_of_measurement: str | None = None
        suggested_display_precision: int | None = None

    class SensorEntity:
        _attr_has_entity_name: bool = False
        _attr_unique_id: str | None = None
        _attr_device_info: Any = None
        entity_description: SensorEntityDescription

        @property
        def unique_id(self) -> str | None:
            return self._attr_unique_id

        @property
        def device_info(self) -> Any:
            return self._attr_device_info

        @property
        def has_entity_name(self) -> bool:
            return self._attr_has_entity_name

    @dataclass
    class SensorExtraStoredData:
        native_value: Any
        native_unit_of_measurement: str | None = None

    class RestoreSensor(SensorEntity):
        _restored_data: SensorExtraStoredData | None = None

        async def async_get_last_sensor_data(self) -> SensorExtraStoredData | None:
            return self._restored_data

    ha_sensor.SensorDeviceClass = SensorDeviceClass
    ha_sensor.SensorStateClass = SensorStateClass
    ha_sensor.SensorEntityDescription = SensorEntityDescription
    ha_sensor.SensorEntity = SensorEntity
    ha_sensor.RestoreSensor = RestoreSensor
    ha_sensor.SensorExtraStoredData = SensorExtraStoredData

    # homeassistant.components.diagnostics
    ha_diag = sys.modules["homeassistant.components.diagnostics"]

    def async_redact_data(data: Any, to_redact: set[str]) -> Any:
        if isinstance(data, dict):
            return {
                k: ("**REDACTED**" if k in to_redact else async_redact_data(v, to_redact))
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [async_redact_data(item, to_redact) for item in data]
        return data

    ha_diag.async_redact_data = async_redact_data
