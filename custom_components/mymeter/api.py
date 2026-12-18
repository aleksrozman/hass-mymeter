"""Async HTTP client and HTML/CSV parsers for MyMeter utility portals.

This module intentionally has zero Home Assistant imports (only `aiohttp` and
Python stdlib) so it can be run and tested standalone in plain Python.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    BACKFILL_CHUNK_DAYS,
    CSV_BOUNDARY_PAD_DAYS,
    DEFAULT_REQUEST_TIMEOUT,
    FORMAT_CSV,
    INTERVAL_HOURLY,
    MAX_LOGIN_ACTION_TASKS,
    USAGE_TYPE_CONSUMPTION,
)
from .exceptions import (
    AuthChallengeRequired,
    CannotConnect,
    InvalidAuth,
    PasswordExpired,
)
from .models import (
    AccountBilling,
    MeasurementUnit,
    MeterInfo,
    PropertyGroup,
    ServiceType,
    UsagePoint,
)
from .statistics import normalize_usage_points

_LOGGER = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CSRF_PATTERNS = (
    re.compile(
        r'<input[^>]*name=["\']__RequestVerificationToken["\'][^>]*value=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
    re.compile(
        r'<input[^>]*value=["\']([^"\']+)["\'][^>]*name=["\']__RequestVerificationToken["\']',
        re.IGNORECASE,
    ),
)

_ACTION_COUNT_RE = re.compile(r"var\s+actionCount\s*=\s*(\d+)\s*;")
_METER_NUMBER_RE = re.compile(r"#\s*([A-Za-z0-9\-]+)")
_AMOUNT_RE = re.compile(r"(-?)\s*\$\s*([\d,]+(?:\.\d{1,2})?)")
_DUE_DATE_RE = re.compile(r"Due\s+(\d{1,2}/\d{1,2}/\d{4})", re.IGNORECASE)
_USAGE_WITH_UNIT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*([A-Za-z³]+)")
_PARTNER_TEXT_RE = re.compile(
    r'class=["\'][^"\']*\bpartnerText\b[^"\']*["\'][^>]*>(.*?)<',
    re.IGNORECASE | re.DOTALL,
)
_UTILITY_SPAN_RE = re.compile(
    r'<span[^>]*class=["\'][^"\']*\butility\b[^"\']*["\'][^>]*>(.*?)</span>',
    re.IGNORECASE | re.DOTALL,
)
_CONTACT_UTILITY_RE = re.compile(r">\s*Contact\s+([^<;]+?)\s*<", re.IGNORECASE)

_TIMESTAMP_FORMATS = (
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y",
)

_METADATA_COLUMNS = frozenset(
    {
        "start",
        "read date",
        "readdate",
        "date",
        "customer-account number",
        "account number",
        "accountnumber",
        "name",
        "meter",
        "location",
        "address",
    }
)


def normalize_portal_url(portal_url: str) -> str:
    """Validate and normalize a user-provided MyMeter portal URL.

    Enforces HTTPS and preserves any subpath prefix while stripping trailing slashes.
    """
    raw = portal_url.strip()
    if not raw:
        raise ValueError("Portal URL is required")
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError("Portal URL must be a valid https:// URL")
    path = parsed.path.rstrip("/")
    return f"https://{parsed.netloc.lower()}{path}"


def portal_slug(portal_url: str) -> str:
    """Derive a Home Assistant-safe lowercase slug (`[a-z0-9_]+`) from a portal URL."""
    parsed = urlparse(normalize_portal_url(portal_url))
    combined = parsed.hostname or parsed.netloc
    if parsed.path:
        combined = f"{combined}_{parsed.path.strip('/')}"
    slug = re.sub(r"[^a-z0-9]+", "_", combined.lower()).strip("_")
    return slug or "mymeter"


def parse_service_type(label: str, value: str = "") -> ServiceType:
    """Map MyMeter service type labels/values to `ServiceType`."""
    lower = label.strip().lower()
    if "water" in lower:
        return ServiceType.WATER
    if "elec" in lower:
        return ServiceType.ELECTRIC
    if "gas" in lower:
        return ServiceType.GAS
    if value == "2":
        return ServiceType.WATER
    return ServiceType.UNSUPPORTED


def parse_unit_header(header: str) -> MeasurementUnit:
    """Map a MyMeter CSV column header or widget unit label to `MeasurementUnit`."""
    cleaned = header.strip().lower().replace(".", "")
    if cleaned in ("gal", "gallon", "gallons"):
        return MeasurementUnit.GALLONS
    if cleaned in ("ccf", "hcf"):
        return MeasurementUnit.CENTUM_CUBIC_FEET
    if cleaned in ("cf", "ft3", "ft³", "cu ft", "cubic feet"):
        return MeasurementUnit.CUBIC_FEET
    if cleaned in ("m3", "m³", "cm", "cubic meters", "cubic meter"):
        return MeasurementUnit.CUBIC_METERS
    if cleaned in ("l", "liter", "liters", "litre", "litres"):
        return MeasurementUnit.LITERS
    if cleaned in ("kwh",):
        return MeasurementUnit.KWH
    if cleaned in ("therm", "therms", "thm"):
        return MeasurementUnit.THERMS
    return MeasurementUnit.UNKNOWN


def meter_selection_id(meter: MeterInfo) -> str:
    """Return a deterministic identifier for selecting a meter/account in config flow."""
    return f"{meter.property_id}:{meter.meter_id}:{meter.service_type.value}"


def parse_utility_name(html: str) -> str | None:
    """Extract the utility's friendly display name from MyMeter portal HTML.

    Checks standard MyMeter template elements in priority order:
    1. `.partnerText` on the login page
    2. `span.utility` in the dashboard header
    3. Footer `Contact <Utility Name>` link (ignoring generic "Contact Us")
    """
    for pattern in (_PARTNER_TEXT_RE, _UTILITY_SPAN_RE):
        match = pattern.search(html)
        if match:
            candidate = " ".join(match.group(1).split()).strip()
            if candidate:
                return candidate

    for match in _CONTACT_UTILITY_RE.finditer(html):
        candidate = " ".join(match.group(1).split()).strip()
        lower = candidate.lower()
        if candidate and lower not in ("us", "support", "customer service", "customer support"):
            return candidate

    return None


def extract_csrf_token(html: str) -> str:
    """Extract the ASP.NET `__RequestVerificationToken` hidden input value from HTML."""
    for pattern in _CSRF_PATTERNS:
        match = pattern.search(html)
        if match:
            return match.group(1)
    return ""


def extract_ajax_html(payload: dict[str, Any]) -> str:
    """Concatenate HTML fragments from a MyMeter `AjaxResults` response envelope."""
    parts: list[str] = []
    for item in payload.get("AjaxResults") or []:
        value = item.get("Value")
        if isinstance(value, str):
            parts.append(value)
    return "\n".join(parts)


def extract_redirect_url(payload: dict[str, Any]) -> str | None:
    """Return the first redirect URL from a MyMeter `AjaxResults` response, if any."""
    for item in payload.get("AjaxResults") or []:
        action = str(item.get("Action") or "").lower()
        value = item.get("Value")
        if action in ("redirect", "location") and isinstance(value, str) and value:
            return value
    return None


@dataclass(slots=True)
class DownloadSettings:
    """Parsed form state from `/Usage/InitializeDownloadSettings` or `UpdateDownloadSettings`."""

    csrf_token: str = ""
    service_types: list[tuple[str, str]] = field(default_factory=list)
    selected_service_type: str = ""
    intervals: list[tuple[str, str]] = field(default_factory=list)
    meters: list[tuple[str, str]] = field(default_factory=list)
    consumption_unit: MeasurementUnit = MeasurementUnit.UNKNOWN


class _PropertyParser(HTMLParser):
    """Parse `#selectMeterGroup` `<li>` property items from `/Dashboard`."""

    def __init__(self) -> None:
        super().__init__()
        self.properties: list[PropertyGroup] = []
        self._in_select_group = False
        self._select_group_depth = 0
        self._in_li = False
        self._current_id = ""
        self._current_is_selected = False
        self._in_h2 = False
        self._in_address = False
        self._name_parts: list[str] = []
        self._addr_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "div" and attr_map.get("id") == "selectMeterGroup":
            self._in_select_group = True
            self._select_group_depth = 1
            return
        if self._in_select_group:
            if tag == "div":
                self._select_group_depth += 1
            if tag == "li" and attr_map.get("data-property-id"):
                self._in_li = True
                self._current_id = attr_map["data-property-id"].strip()
                classes = attr_map.get("class", "").split()
                self._current_is_selected = "current" in classes
                self._name_parts = []
                self._addr_parts = []
            elif self._in_li:
                if tag == "h2":
                    self._in_h2 = True
                elif "property-address" in attr_map.get("class", ""):
                    self._in_address = True
                    if attr_map.get("title"):
                        self._addr_parts.append(attr_map["title"])

    def handle_endtag(self, tag: str) -> None:
        if not self._in_select_group:
            return
        if tag == "div":
            self._select_group_depth -= 1
            if self._select_group_depth <= 0:
                self._in_select_group = False
        elif tag == "h2" and self._in_h2:
            self._in_h2 = False
        elif tag == "h4" and self._in_address:
            self._in_address = False
        elif tag == "li" and self._in_li:
            name = " ".join("".join(self._name_parts).split()) or f"Property {self._current_id}"
            address = " ".join("".join(self._addr_parts).split())
            self.properties.append(
                PropertyGroup(
                    property_id=self._current_id,
                    name=name,
                    address=address,
                    is_current=self._current_is_selected,
                )
            )
            self._in_li = False

    def handle_data(self, data: str) -> None:
        if self._in_h2:
            self._name_parts.append(data)
        elif self._in_address and not self._addr_parts:
            self._addr_parts.append(data)


def parse_properties(dashboard_html: str) -> list[PropertyGroup]:
    """Extract property / meter group records from the `/Dashboard` HTML."""
    parser = _PropertyParser()
    parser.feed(dashboard_html)
    return parser.properties


class _DownloadSettingsParser(HTMLParser):
    """Parse service types, intervals, meters, and unit from download settings HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.settings = DownloadSettings()
        self._current_select: str | None = None
        self._current_option_val: str = ""
        self._current_option_selected: bool = False
        self._option_text: list[str] = []
        self._meter_values: dict[str, str] = {}
        self._meter_labels: dict[str, str] = {}
        self._current_label_for: str | None = None
        self._label_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "select":
            sel_id = attr_map.get("id", "")
            if sel_id in ("SelectedServiceType", "SelectedInterval"):
                self._current_select = sel_id
        elif tag == "option" and self._current_select:
            self._current_option_val = attr_map.get("value", "").strip()
            self._current_option_selected = "selected" in attr_map
            self._option_text = []
        elif tag == "input":
            name = attr_map.get("name", "")
            val = attr_map.get("value", "")
            if name == "__RequestVerificationToken" and val and not self.settings.csrf_token:
                self.settings.csrf_token = val
            m = re.match(r"Meters\[(\d+)\]\.Value$", name)
            if m and val:
                self._meter_values[m.group(1)] = val.strip()
            if (
                attr_map.get("datatype", "").lower() == "consumption"
                and attr_map.get("dataname")
                and self.settings.consumption_unit == MeasurementUnit.UNKNOWN
            ):
                self.settings.consumption_unit = parse_unit_header(attr_map["dataname"])
        elif tag == "label":
            for_attr = attr_map.get("for", "")
            m = re.match(r"Meters_(\d+)__Selected$", for_attr)
            if m:
                self._current_label_for = m.group(1)
                self._label_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._current_select = None
        elif tag == "option" and self._current_select:
            text = " ".join("".join(self._option_text).split())
            if self._current_select == "SelectedServiceType":
                self.settings.service_types.append((self._current_option_val, text))
                if self._current_option_selected:
                    self.settings.selected_service_type = self._current_option_val
            elif self._current_select == "SelectedInterval":
                self.settings.intervals.append((self._current_option_val, text))
            self._option_text = []
        elif tag == "label" and self._current_label_for is not None:
            self._meter_labels[self._current_label_for] = " ".join(
                "".join(self._label_text).split()
            )
            self._current_label_for = None
            self._label_text = []

    def handle_data(self, data: str) -> None:
        if self._current_select:
            self._option_text.append(data)
        if self._current_label_for is not None:
            self._label_text.append(data)

    def finalize(self) -> DownloadSettings:
        for idx in sorted(self._meter_values, key=int):
            meter_id = self._meter_values[idx]
            label = self._meter_labels.get(idx, f"Meter #{meter_id}")
            self.settings.meters.append((meter_id, label))
        return self.settings


def parse_download_settings(html: str) -> DownloadSettings:
    """Parse `/Usage/InitializeDownloadSettings` or `UpdateDownloadSettings` HTML."""
    parser = _DownloadSettingsParser()
    parser.feed(html)
    settings = parser.finalize()
    if not settings.csrf_token:
        settings.csrf_token = extract_csrf_token(html)
    return settings


def extract_meter_number(label: str, fallback_id: str) -> str:
    """Extract a clean meter identifier from a label like `'Meter #12345678 (WK1)'`."""
    match = _METER_NUMBER_RE.search(label)
    if match:
        return match.group(1)
    cleaned = re.sub(r"[^A-Za-z0-9\-]+", "", label)
    return cleaned or fallback_id


def mask_account_number(account_id: str) -> str:
    """Return a privacy-safe short display identifier (last 4 characters) for an account."""
    stripped = account_id.strip()
    if len(stripped) <= 4:
        return stripped
    return stripped[-4:]


class _ManageAccountsParser(HTMLParser):
    """Parse account balance and due date blocks from `/ManageAccounts`."""

    def __init__(self) -> None:
        super().__init__()
        self.accounts: list[AccountBilling] = []
        self._in_balance_container = False
        self._depth = 0
        self._acct_id = ""
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "div":
            classes = attr_map.get("class", "").split()
            if "AccountBalanceContainer" in classes and attr_map.get("data-acct"):
                self._in_balance_container = True
                self._depth = 1
                self._acct_id = attr_map["data-acct"].strip()
                self._text_parts = []
                return
            if self._in_balance_container:
                self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self._in_balance_container and tag == "div":
            self._depth -= 1
            if self._depth <= 0:
                text = " ".join("".join(self._text_parts).split())
                balance: float | None = None
                due_date: date | None = None
                m_amt = _AMOUNT_RE.search(text)
                if m_amt:
                    sign = -1.0 if m_amt.group(1) == "-" else 1.0
                    balance = sign * float(m_amt.group(2).replace(",", ""))
                else:
                    _LOGGER.warning(
                        "Could not parse current balance from /ManageAccounts HTML; "
                        "resetting current_balance to None (portal markup may have changed)"
                    )
                m_due = _DUE_DATE_RE.search(text)
                if m_due:
                    try:
                        due_date = datetime.strptime(m_due.group(1), "%m/%d/%Y").date()
                    except ValueError:
                        due_date = None
                        _LOGGER.warning(
                            "Could not parse bill due date from /ManageAccounts HTML; "
                            "resetting bill_due_date to None"
                        )
                else:
                    _LOGGER.warning(
                        "Could not find bill due date in /ManageAccounts HTML; "
                        "resetting bill_due_date to None (portal markup may have changed)"
                    )
                self.accounts.append(
                    AccountBilling(
                        account_id=self._acct_id,
                        account_display_id=mask_account_number(self._acct_id),
                        current_balance=balance,
                        bill_due_date=due_date,
                    )
                )
                self._in_balance_container = False

    def handle_data(self, data: str) -> None:
        if self._in_balance_container:
            self._text_parts.append(data)


def parse_manage_accounts(html: str) -> list[AccountBilling]:
    """Parse account balances and due dates from `/ManageAccounts` HTML."""
    parser = _ManageAccountsParser()
    parser.feed(html)
    # Deduplicate by account_id preserving first occurrence
    seen: set[str] = set()
    unique: list[AccountBilling] = []
    for acct in parser.accounts:
        if acct.account_id not in seen:
            seen.add(acct.account_id)
            unique.append(acct)
    return unique


class _TransactionsTableParser(HTMLParser):
    """Parse HTML table rows from `/ManageAccounts/Transactions`."""

    def __init__(self) -> None:
        super().__init__()
        self.headers: list[str] = []
        self.rows: list[list[str]] = []
        self._in_tr = False
        self._in_cell = False
        self._cell_tag = ""
        self._current_row: list[str] = []
        self._cell_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._in_tr = True
            self._current_row = []
        elif self._in_tr and tag in ("th", "td"):
            self._in_cell = True
            self._cell_tag = tag
            self._cell_parts = []

    def handle_endtag(self, tag: str) -> None:
        if self._in_cell and tag == self._cell_tag:
            text = " ".join("".join(self._cell_parts).split())
            self._current_row.append(text)
            self._in_cell = False
        elif tag == "tr" and self._in_tr:
            if self._current_row:
                if not self.headers and any(
                    h.lower() in ("date", "type", "amount", "usage") for h in self._current_row
                ):
                    self.headers = [h.lower() for h in self._current_row]
                else:
                    self.rows.append(self._current_row)
            self._in_tr = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_parts.append(data)


def parse_latest_bill_from_transactions(
    html: str,
) -> tuple[float | None, MeasurementUnit, float | None, date | None]:
    """Extract `(usage, unit, amount, ending_date)` from the latest Bill row."""
    parser = _TransactionsTableParser()
    parser.feed(html)
    if not parser.headers or not parser.rows:
        _LOGGER.warning(
            "Could not locate transactions table in /ManageAccounts/Transactions HTML; "
            "resetting last bill fields to None (portal markup may have changed)"
        )
        return None, MeasurementUnit.UNKNOWN, None, None

    def _col(names: tuple[str, ...]) -> int | None:
        for i, header in enumerate(parser.headers):
            if any(name in header for name in names):
                return i
        return None

    type_idx = _col(("type",))
    usage_idx = _col(("usage",))
    ending_idx = _col(("ending",))
    amount_idx = _col(("amount",))

    for row in parser.rows:
        if type_idx is not None and type_idx < len(row):
            if "bill" not in row[type_idx].lower():
                continue
        else:
            continue

        bill_usage: float | None = None
        bill_unit = MeasurementUnit.UNKNOWN
        if usage_idx is not None and usage_idx < len(row):
            m_usage = _USAGE_WITH_UNIT_RE.search(row[usage_idx])
            if m_usage:
                bill_usage = float(m_usage.group(1).replace(",", ""))
                bill_unit = parse_unit_header(m_usage.group(2))

        bill_amount: float | None = None
        if amount_idx is not None and amount_idx < len(row):
            m_amt = _AMOUNT_RE.search(row[amount_idx])
            if m_amt:
                sign = -1.0 if m_amt.group(1) == "-" else 1.0
                bill_amount = sign * float(m_amt.group(2).replace(",", ""))

        bill_end: date | None = None
        if ending_idx is not None and ending_idx < len(row):
            raw_end = row[ending_idx].strip()
            for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
                try:
                    bill_end = datetime.strptime(raw_end, fmt).date()
                    break
                except ValueError:
                    continue

        missing_fields = [
            name
            for name, value in (
                ("last_bill_usage", bill_usage),
                ("last_bill_amount", bill_amount),
                ("last_bill_end_date", bill_end),
            )
            if value is None
        ]
        if missing_fields:
            _LOGGER.warning(
                "Could not parse %s from latest Bill row in /ManageAccounts/Transactions HTML; "
                "resetting missing field(s) to None (portal markup may have changed)",
                ", ".join(missing_fields),
            )

        return bill_usage, bill_unit, bill_amount, bill_end

    _LOGGER.warning(
        "No Bill row found in /ManageAccounts/Transactions HTML; "
        "resetting last bill fields to None (portal markup may have changed)"
    )
    return None, MeasurementUnit.UNKNOWN, None, None


def parse_widget_usage_since_bill(html: str) -> float | None:
    """Parse `Usage Since Last Bill` numeric value from `/Dashboard/WidgetOverlay` HTML."""
    # Look for the card titled "Usage Since Last Bill" and extract its primary <h2> number.
    idx = html.lower().find("usage since last bill")
    if idx == -1:
        _LOGGER.warning(
            "Could not find 'Usage Since Last Bill' card in /Dashboard/WidgetOverlay HTML; "
            "resetting to None (portal widget markup may have changed)"
        )
        return None
    snippet = html[idx : idx + 1500]
    m = re.search(r"<h2[^>]*>\s*([\d,]+(?:\.\d+)?)", snippet, re.IGNORECASE)
    if not m:
        _LOGGER.warning(
            "Could not parse numeric value from 'Usage Since Last Bill' widget HTML; "
            "resetting to None (portal widget markup may have changed)"
        )
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        _LOGGER.warning(
            "Invalid numeric value in 'Usage Since Last Bill' widget HTML; resetting to None"
        )
        return None


def _parse_local_timestamp(raw: str) -> datetime | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    for fmt in _TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(cleaned).replace(tzinfo=None)
    except ValueError:
        return None


def parse_usage_csv(
    csv_text: str,
    tz_name: str,
    *,
    expected_meter_number: str | None = None,
) -> tuple[MeasurementUnit, list[UsagePoint]]:
    """Parse MyMeter CSV usage export into UTC-normalized, deduplicated `UsagePoint`s.

    Handles:
    - UTF-8 BOM
    - Dynamic unit detection from the consumption column header
    - Optional filtering by `expected_meter_number` when the `Meter` column is present
    - Chronological DST fall-back `fold=0` / `fold=1` disambiguation
    - Deduplication by UTC hour (keeping last value, never summing)
    """
    stripped = csv_text.lstrip("\ufeff").strip()
    if not stripped:
        return MeasurementUnit.UNKNOWN, []

    reader = csv.DictReader(io.StringIO(stripped))
    if not reader.fieldnames:
        return MeasurementUnit.UNKNOWN, []

    fieldnames = [f.strip() for f in reader.fieldnames if f is not None]
    date_col = fieldnames[0]
    for col in fieldnames:
        if col.lower() in ("start", "read date", "readdate", "date"):
            date_col = col
            break

    meter_col: str | None = None
    for col in fieldnames:
        if col.lower() == "meter":
            meter_col = col
            break

    value_col: str | None = None
    detected_unit = MeasurementUnit.UNKNOWN
    for col in reversed(fieldnames):
        if col == date_col or col.lower() in _METADATA_COLUMNS:
            continue
        unit = parse_unit_header(col)
        if unit != MeasurementUnit.UNKNOWN:
            value_col = col
            detected_unit = unit
            break
    if value_col is None:
        # Fallback: last non-metadata column if unit name is unrecognized
        for col in reversed(fieldnames):
            if col != date_col and col.lower() not in _METADATA_COLUMNS:
                value_col = col
                break

    if value_col is None:
        return MeasurementUnit.UNKNOWN, []

    tz = ZoneInfo(tz_name)
    raw_points: list[UsagePoint] = []
    prev_naive: datetime | None = None

    for row in reader:
        # Normalize keys in case of extra whitespace in headers
        norm_row = {(k.strip() if k else ""): (v or "").strip() for k, v in row.items()}

        if expected_meter_number and meter_col:
            row_meter = norm_row.get(meter_col, "")
            if row_meter and expected_meter_number not in row_meter:
                continue

        naive_dt = _parse_local_timestamp(norm_row.get(date_col, ""))
        if naive_dt is None:
            continue

        raw_val = norm_row.get(value_col, "").replace(",", "")
        if not raw_val:
            continue
        try:
            usage_val = float(raw_val)
        except ValueError:
            _LOGGER.warning("Skipping non-numeric usage row value: %r", raw_val)
            continue

        # Chronological DST fall-back disambiguation:
        # On fall-back day, local 01:00 appears twice consecutively (first fold=0 CDT,
        # second fold=1 CST). Only treat as fold=1 if the local timestamp is actually
        # ambiguous in `tz` AND repeats or steps backward by <= 1 hour.
        fold = 0
        if prev_naive is not None and naive_dt <= prev_naive:
            delta = prev_naive - naive_dt
            if delta <= timedelta(hours=1):
                t0 = naive_dt.replace(tzinfo=tz, fold=0).astimezone(UTC)
                t1 = naive_dt.replace(tzinfo=tz, fold=1).astimezone(UTC)
                if t0 != t1:
                    fold = 1
        prev_naive = naive_dt

        utc_dt = naive_dt.replace(tzinfo=tz, fold=fold).astimezone(UTC)
        raw_points.append(UsagePoint(timestamp_utc=utc_dt, usage=usage_val))

    return detected_unit, normalize_usage_points(raw_points)


class MyMeterClient:
    """Async client for MyMeter-powered utility portals."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        portal_url: str,
        username: str,
        password: str,
        tz_name: str,
        *,
        timeout: int = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        """Initialize the MyMeter client."""
        self._session = session
        self.base_url = normalize_portal_url(portal_url)
        self.portal_slug = portal_slug(self.base_url)
        self.username = username
        self._password = password
        self.tz_name = tz_name
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._lock = asyncio.Lock()
        self._current_property_id: str | None = None
        self.utility_name: str | None = None

    def _build_url(self, path: str) -> str:
        """Resolve an absolute or portal-relative path against `self.base_url`."""
        if path.startswith(("http://", "https://")):
            return path
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    def _default_headers(
        self, *, ajax: bool = False, referer: str = "/Dashboard"
    ) -> dict[str, str]:
        headers = {
            "User-Agent": _USER_AGENT,
            "Referer": self._build_url(referer),
        }
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        data: list[tuple[str, str]] | dict[str, str] | None = None,
        ajax: bool = False,
        referer: str = "/Dashboard",
    ) -> tuple[int, str, str]:
        """Execute an HTTP request and return `(status, final_url, body_text)`."""
        url = self._build_url(path)
        headers = self._default_headers(ajax=ajax, referer=referer)
        if data is not None:
            headers["Origin"] = (
                urlparse(self.base_url).scheme + "://" + urlparse(self.base_url).netloc
            )

        try:
            async with self._session.request(
                method,
                url,
                data=data,
                headers=headers,
                timeout=self._timeout,
            ) as resp:
                text = await resp.text(errors="replace")
                if resp.status >= 500:
                    raise CannotConnect(f"Portal server error ({resp.status}) for {path}")
                return resp.status, str(resp.url), text
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(f"Error communicating with MyMeter portal: {err}") from err

    def _looks_like_login_page(self, final_url: str, body: str) -> bool:
        """Detect when an expired session redirected back to the login page."""
        parsed_final = urlparse(final_url)
        parsed_base = urlparse(self.base_url)
        if parsed_final.path.rstrip("/") == parsed_base.path.rstrip("/") and (
            'id="LoginEmail"' in body or "/Home/Login" in body
        ):
            return True
        return "/Home/Login" in parsed_final.path

    async def async_login(self, *, run_sync_actions: bool = True) -> None:
        """Authenticate with the MyMeter portal and optionally complete LoginActions sync."""
        async with self._lock:
            await self._async_login_unlocked(run_sync_actions=run_sync_actions)

    async def _async_login_unlocked(self, *, run_sync_actions: bool = True) -> None:
        status, _, home_html = await self._request("GET", "/", referer="/")
        if status != 200:
            raise CannotConnect(f"Unexpected status {status} loading portal homepage")

        detected_name = parse_utility_name(home_html)
        if detected_name:
            self.utility_name = detected_name

        csrf_token = extract_csrf_token(home_html)
        if not csrf_token:
            raise CannotConnect("Could not locate anti-forgery token on portal login page")

        form_data = {
            "RedirectUrl": "",
            "LoginErrorMessage": "",
            "LoginEmail": self.username,
            "LoginPassword": self._password,
            "ExternalLogin": "False",
            "TwoFactorRendered": "False",
            "SecretQuestionRendered": "False",
            "__RequestVerificationToken": csrf_token,
        }
        status, _, login_body = await self._request(
            "POST", "/Home/Login", data=form_data, ajax=True, referer="/"
        )
        if status in (401, 403):
            raise InvalidAuth("Authentication rejected by portal")
        if status != 200:
            raise CannotConnect(f"Unexpected status {status} from /Home/Login")

        try:
            payload = json.loads(login_body)
        except json.JSONDecodeError as err:
            raise CannotConnect("Unexpected non-JSON response from /Home/Login") from err

        data = payload.get("Data") or {}
        if isinstance(data, dict):
            if data.get("LoginErrorMessage"):
                raise InvalidAuth(str(data["LoginErrorMessage"]))
            if data.get("SecretQuestionError") or data.get("RecaptchaOnLogin"):
                raise AuthChallengeRequired("Portal requires interactive login verification")
            if data.get("PasswordExpiredModalData"):
                raise PasswordExpired("Portal password has expired")

        redirect_url = extract_redirect_url(payload)
        if not redirect_url:
            raise InvalidAuth("Login did not return a post-authentication redirect")

        if run_sync_actions and "loginactions" in redirect_url.lower():
            await self._run_login_actions(redirect_url)

        self._current_property_id = None

    async def _run_login_actions(self, login_actions_url: str) -> None:
        """Execute MyMeter's post-login `LoadIntegrationData` sync tasks concurrently."""
        resolved = urljoin(f"{self.base_url}/", login_actions_url)
        status, _, la_html = await self._request("GET", resolved, referer="/")
        if status != 200:
            _LOGGER.warning("LoginActions page returned status %s; continuing", status)
            return

        la_token = extract_csrf_token(la_html)
        m_count = _ACTION_COUNT_RE.search(la_html)
        if not m_count or not la_token:
            _LOGGER.warning(
                "Could not extract LoginActions sync metadata (actionCount=%s, csrf_present=%s); "
                "continuing to Dashboard",
                bool(m_count),
                bool(la_token),
            )
        action_count = min(int(m_count.group(1)) if m_count else 0, MAX_LOGIN_ACTION_TASKS)

        if action_count > 0 and la_token:
            sem = asyncio.Semaphore(5)

            async def _run_task(task_id: int) -> None:
                async with sem:
                    try:
                        await self._request(
                            "POST",
                            "/Integration/LoadIntegrationData",
                            data={
                                "taskId": str(task_id),
                                "__RequestVerificationToken": la_token,
                            },
                            ajax=True,
                            referer=resolved,
                        )
                    except CannotConnect:
                        _LOGGER.warning("LoginActions task %s failed; continuing", task_id)

            await asyncio.gather(*(_run_task(i) for i in range(action_count)))

        try:
            await self._request(
                "GET", "/Integration/LoginActionsComplete", ajax=True, referer=resolved
            )
        except CannotConnect:
            _LOGGER.warning("LoginActionsComplete failed; continuing to Dashboard")

    async def _select_property_unlocked(self, property_id: str) -> None:
        """Switch the active property/meter group in the MyMeter session when needed."""
        if not property_id or self._current_property_id == property_id:
            return
        await self._request(
            "GET",
            f"/Dashboard/SetMeterGroup?meterGroupId={property_id}",
            referer="/Dashboard",
        )
        self._current_property_id = property_id

    async def async_discover_meters(self) -> list[MeterInfo]:
        """Discover all properties, supported service types, and meters on the account."""
        async with self._lock:
            status, final_url, dash_html = await self._request("GET", "/Dashboard")
            if self._looks_like_login_page(final_url, dash_html):
                await self._async_login_unlocked(run_sync_actions=False)
                status, final_url, dash_html = await self._request("GET", "/Dashboard")
            if status != 200:
                raise CannotConnect(f"Failed to load /Dashboard (status {status})")

            if not self.utility_name:
                self.utility_name = parse_utility_name(dash_html)
            if not self.utility_name:
                _LOGGER.warning(
                    "Could not extract utility display name from portal HTML; "
                    "falling back to portal hostname"
                )

            properties = parse_properties(dash_html)
            if not properties:
                _LOGGER.warning(
                    "Could not find property groups (#selectMeterGroup) in /Dashboard HTML; "
                    "falling back to default property (portal markup may have changed)"
                )
                properties = [PropertyGroup(property_id="", name="Default", is_current=True)]
            else:
                for prop in properties:
                    if prop.is_current:
                        self._current_property_id = prop.property_id
                        break

            # Best-effort account info lookup so meters can carry masked account IDs
            accounts_by_index: list[AccountBilling] = []
            try:
                ma_status, _, ma_html = await self._request("GET", "/ManageAccounts")
                if ma_status == 200:
                    accounts_by_index = parse_manage_accounts(ma_html)
                    if not accounts_by_index:
                        _LOGGER.warning(
                            "Could not find AccountBalanceContainer entries in /ManageAccounts "
                            "during meter discovery; account metadata will default to empty"
                        )
                else:
                    _LOGGER.warning(
                        "/ManageAccounts returned status %s during meter discovery; "
                        "account metadata will default to empty",
                        ma_status,
                    )
            except CannotConnect:
                _LOGGER.warning(
                    "Could not reach /ManageAccounts during meter discovery; "
                    "account metadata will default to empty"
                )

            default_account_id = accounts_by_index[0].account_id if accounts_by_index else ""
            default_account_display = (
                accounts_by_index[0].account_display_id if accounts_by_index else ""
            )

            discovered: list[MeterInfo] = []
            seen_keys: set[tuple[str, str, ServiceType]] = set()

            for prop in properties:
                if len(properties) > 1 and prop.property_id:
                    await self._select_property_unlocked(prop.property_id)

                init_status, _, init_body = await self._request(
                    "GET", "/Usage/InitializeDownloadSettings", ajax=True
                )
                if init_status != 200:
                    _LOGGER.warning(
                        "InitializeDownloadSettings returned status %s for property %s",
                        init_status,
                        prop.property_id,
                    )
                    continue

                try:
                    init_json = json.loads(init_body)
                    init_html = extract_ajax_html(init_json)
                except json.JSONDecodeError:
                    init_html = init_body

                base_settings = parse_download_settings(init_html)
                if not base_settings.service_types:
                    _LOGGER.warning(
                        "Could not find SelectedServiceType options in download settings HTML; "
                        "falling back to default Water service type"
                    )
                service_types = base_settings.service_types or [
                    (base_settings.selected_service_type or "2", "Water")
                ]

                for st_val, st_label in service_types:
                    svc_type = parse_service_type(st_label, st_val)
                    if svc_type == ServiceType.UNSUPPORTED:
                        continue

                    settings = base_settings
                    if (
                        base_settings.selected_service_type
                        and st_val != base_settings.selected_service_type
                        and base_settings.csrf_token
                    ):
                        upd_status, _, upd_body = await self._request(
                            "POST",
                            "/Usage/UpdateDownloadSettings",
                            data={
                                "HasMultipleUsageTypes": "False",
                                "SelectedFormat": FORMAT_CSV,
                                "SelectedServiceType": st_val,
                                "SelectedInterval": INTERVAL_HOURLY,
                                "SelectedUsageType": USAGE_TYPE_CONSUMPTION,
                                "__RequestVerificationToken": base_settings.csrf_token,
                            },
                            ajax=True,
                        )
                        if upd_status == 200:
                            try:
                                settings = parse_download_settings(
                                    extract_ajax_html(json.loads(upd_body))
                                )
                            except json.JSONDecodeError:
                                settings = parse_download_settings(upd_body)

                    hourly_val = INTERVAL_HOURLY
                    hourly_avail = False
                    for iv_val, iv_label in settings.intervals:
                        if "hour" in iv_label.lower() or iv_val == INTERVAL_HOURLY:
                            hourly_val = iv_val
                            hourly_avail = True
                            break
                    if not settings.intervals:
                        _LOGGER.warning(
                            "Could not find SelectedInterval options in download settings HTML; "
                            "falling back to Hourly interval"
                        )
                        hourly_avail = True

                    if not settings.meters:
                        _LOGGER.warning(
                            "No meters found in download settings HTML for service type %s",
                            st_label,
                        )

                    for meter_id, meter_label in settings.meters:
                        dedup_key = (prop.property_id, meter_id, svc_type)
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)

                        unit = settings.consumption_unit
                        if unit == MeasurementUnit.UNKNOWN and svc_type == ServiceType.WATER:
                            unit = MeasurementUnit.GALLONS

                        discovered.append(
                            MeterInfo(
                                meter_id=meter_id,
                                meter_number=extract_meter_number(meter_label, meter_id),
                                label=meter_label,
                                property_id=prop.property_id,
                                property_name=prop.name,
                                service_type=svc_type,
                                service_type_value=st_val,
                                unit=unit,
                                hourly_interval_value=hourly_val,
                                hourly_available=hourly_avail,
                                account_id=default_account_id,
                                account_display_id=default_account_display,
                            )
                        )

            return discovered

    async def _download_csv_chunk(
        self,
        meter: MeterInfo,
        start_date: date,
        end_date: date,
        csrf_token: str,
    ) -> str:
        """Download a single padded CSV chunk for `meter`."""
        padded_start = start_date - timedelta(days=CSV_BOUNDARY_PAD_DAYS)
        padded_end = end_date + timedelta(days=CSV_BOUNDARY_PAD_DAYS)

        # IMPORTANT: ASP.NET MVC model binding requires contiguous 0-based indices
        # for ColumnOptions[0..N] and RowOptions[0..N].
        payload: list[tuple[str, str]] = [
            ("HasMultipleUsageTypes", "False"),
            ("FileFormat", "download-usage-csv"),
            ("SelectedFormat", FORMAT_CSV),
            ("SelectedServiceType", meter.service_type_value),
            ("ThirdPartyPODID", ""),
            ("Meters[0].Value", meter.meter_id),
            ("Meters[0].Selected", "true"),
            ("SelectedInterval", meter.hourly_interval_value),
            ("SelectedUsageType", USAGE_TYPE_CONSUMPTION),
            ("Start", padded_start.isoformat()),
            ("End", padded_end.isoformat()),
            ("ColumnOptions[0].Value", "ReadDate"),
            ("ColumnOptions[0].Name", "ReadDate"),
            ("ColumnOptions[0].Checked", "true"),
            ("ColumnOptions[1].Value", "Meter"),
            ("ColumnOptions[1].Name", "Meter"),
            ("ColumnOptions[1].Checked", "true"),
            ("ColumnOptions[2].Value", "Consumption"),
            ("ColumnOptions[2].Name", "Consumption"),
            ("ColumnOptions[2].Checked", "true"),
            ("RowOptions[0].Value", "ReadDate"),
            ("RowOptions[0].Name", "Read Date"),
            ("RowOptions[0].Desc", "false"),
            ("__RequestVerificationToken", csrf_token),
        ]

        status, final_url, body = await self._request(
            "POST", "/Usage/Download", data=payload, ajax=False
        )
        if status != 200:
            raise CannotConnect(f"/Usage/Download returned HTTP {status}")
        if self._looks_like_login_page(final_url, body) or body.lstrip().startswith("<!doctype"):
            raise _SessionExpiredError("Session expired or redirected to HTML during download")
        return body

    async def _get_download_csrf_unlocked(self) -> str:
        status, final_url, body = await self._request(
            "GET", "/Usage/InitializeDownloadSettings", ajax=True
        )
        if status != 200 or self._looks_like_login_page(final_url, body):
            raise _SessionExpiredError("Session expired fetching download settings")
        try:
            html = extract_ajax_html(json.loads(body))
        except json.JSONDecodeError:
            html = body
        token = extract_csrf_token(html)
        if not token:
            raise CannotConnect("Could not extract CSRF token for usage download")
        return token

    async def async_get_hourly_usage(
        self,
        meter: MeterInfo,
        start_date: date,
        end_date: date,
    ) -> tuple[MeasurementUnit, list[UsagePoint]]:
        """Download hourly CSV usage for `meter` between local dates `[start_date, end_date]`.

        Automatically chunks ranges longer than `BACKFILL_CHUNK_DAYS`, pads each request
        by +/- 1 day to counter the portal's UTC-midnight shift, resolves DST folds, and
        returns deduplicated UTC-sorted `UsagePoint`s.
        """
        async with self._lock:
            return await self._async_get_hourly_usage_unlocked(
                meter, start_date, end_date, allow_relogin=True
            )

    async def _async_get_hourly_usage_unlocked(
        self,
        meter: MeterInfo,
        start_date: date,
        end_date: date,
        *,
        allow_relogin: bool,
    ) -> tuple[MeasurementUnit, list[UsagePoint]]:
        try:
            if meter.property_id:
                await self._select_property_unlocked(meter.property_id)
            csrf_token = await self._get_download_csrf_unlocked()

            all_points: list[UsagePoint] = []
            detected_unit = meter.unit

            chunk_start = start_date
            while chunk_start <= end_date:
                chunk_end = min(
                    chunk_start + timedelta(days=BACKFILL_CHUNK_DAYS - 1),
                    end_date,
                )
                csv_text = await self._download_csv_chunk(meter, chunk_start, chunk_end, csrf_token)
                unit, pts = parse_usage_csv(
                    csv_text,
                    self.tz_name,
                    expected_meter_number=meter.meter_number,
                )
                if unit != MeasurementUnit.UNKNOWN:
                    detected_unit = unit
                all_points.extend(pts)
                chunk_start = chunk_end + timedelta(days=1)

            # Filter strictly to the requested local calendar date bounds
            tz = ZoneInfo(self.tz_name)
            start_utc = datetime.combine(start_date, time.min, tzinfo=tz).astimezone(UTC)
            end_utc = datetime.combine(
                end_date + timedelta(days=1), time.min, tzinfo=tz
            ).astimezone(UTC) - timedelta(seconds=1)
            return detected_unit, normalize_usage_points(
                all_points, start_utc=start_utc, end_utc=end_utc
            )

        except _SessionExpiredError:
            if not allow_relogin:
                raise CannotConnect("Portal session repeatedly expired during download") from None
            _LOGGER.debug("Portal session expired during download; re-authenticating once")
            await self._async_login_unlocked(run_sync_actions=False)
            return await self._async_get_hourly_usage_unlocked(
                meter, start_date, end_date, allow_relogin=False
            )

    async def async_get_billing(self) -> dict[str, AccountBilling]:
        """Fetch account balances, due dates, and latest bill summaries (best-effort)."""
        async with self._lock:
            try:
                status, final_url, html = await self._request("GET", "/ManageAccounts")
                if status != 200 or self._looks_like_login_page(final_url, html):
                    _LOGGER.warning(
                        "Could not load /ManageAccounts (status=%s); resetting billing values to None",
                        status,
                    )
                    return {}
            except CannotConnect as err:
                _LOGGER.warning(
                    "Error loading /ManageAccounts (%s); resetting billing values to None",
                    err,
                )
                return {}

            accounts = parse_manage_accounts(html)
            if not accounts:
                _LOGGER.warning(
                    "Could not find AccountBalanceContainer entries in /ManageAccounts HTML; "
                    "resetting billing values to None (portal markup may have changed)"
                )
                return {}

            csrf_token = extract_csrf_token(html)
            if not csrf_token:
                _LOGGER.warning(
                    "Missing CSRF token on /ManageAccounts; skipping Transactions lookup and "
                    "resetting last bill fields to None"
                )
            results: dict[str, AccountBilling] = {}

            for acct in accounts:
                if csrf_token:
                    try:
                        tx_status, _, tx_body = await self._request(
                            "POST",
                            "/ManageAccounts/Transactions",
                            data={
                                "accountNumber": acct.account_id,
                                "__RequestVerificationToken": csrf_token,
                            },
                            ajax=True,
                            referer="/ManageAccounts",
                        )
                        if tx_status == 200:
                            try:
                                tx_html = extract_ajax_html(json.loads(tx_body))
                            except json.JSONDecodeError:
                                tx_html = tx_body
                            usage, unit, amount, end_date = parse_latest_bill_from_transactions(
                                tx_html
                            )
                            acct.last_bill_usage = usage
                            if unit != MeasurementUnit.UNKNOWN:
                                acct.last_bill_usage_unit = unit
                            acct.last_bill_amount = amount
                            acct.last_bill_end_date = end_date
                        else:
                            _LOGGER.warning(
                                "/ManageAccounts/Transactions returned status %s; "
                                "resetting last bill fields to None",
                                tx_status,
                            )
                    except CannotConnect as err:
                        _LOGGER.warning(
                            "Error loading /ManageAccounts/Transactions (%s); "
                            "resetting last bill fields to None",
                            err,
                        )
                results[acct.account_id] = acct

            return results

    async def async_get_widget_usage_since_bill(
        self, property_id: str | None = None
    ) -> float | None:
        """Fetch `Usage Since Last Bill` from `/Dashboard/WidgetOverlay` (best-effort)."""
        async with self._lock:
            try:
                if property_id:
                    await self._select_property_unlocked(property_id)
                dash_status, _, dash_html = await self._request("GET", "/Dashboard")
                if dash_status != 200:
                    _LOGGER.warning(
                        "Could not load /Dashboard for WidgetOverlay (status=%s); "
                        "resetting widget usage-since-last-bill to None",
                        dash_status,
                    )
                    return None
                csrf_token = extract_csrf_token(dash_html)
                if not csrf_token:
                    _LOGGER.warning(
                        "Missing CSRF token on /Dashboard; skipping WidgetOverlay and "
                        "resetting widget usage-since-last-bill to None"
                    )
                    return None
                status, _, body = await self._request(
                    "POST",
                    "/Dashboard/WidgetOverlay",
                    data={
                        "position": "4",
                        "__RequestVerificationToken": csrf_token,
                    },
                    ajax=True,
                )
                if status != 200:
                    _LOGGER.warning(
                        "/Dashboard/WidgetOverlay returned status %s; "
                        "resetting widget usage-since-last-bill to None",
                        status,
                    )
                    return None
                try:
                    overlay_html = extract_ajax_html(json.loads(body))
                except json.JSONDecodeError:
                    overlay_html = body
                return parse_widget_usage_since_bill(overlay_html)
            except CannotConnect as err:
                _LOGGER.warning(
                    "Error loading /Dashboard/WidgetOverlay (%s); "
                    "resetting widget usage-since-last-bill to None",
                    err,
                )
                return None


class _SessionExpiredError(Exception):
    """Internal sentinel indicating the MyMeter session expired mid-operation."""
