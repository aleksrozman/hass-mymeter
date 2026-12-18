# AGENTS.md — Engineering Guide for AI Agents & Contributors

This repository implements **`hass-mymeter`**, a public, utility-agnostic Home Assistant custom integration (domain: `mymeter`) for customer portals powered by MyMeter (Accelerated Innovations / VertexOne).

---

## 1. Repository Architecture & Strict Module Boundaries

```text
custom_components/mymeter/
├── __init__.py       # Deferred HA imports so pure submodules work without HA installed
├── api.py            # Pure async MyMeter HTTP client & HTML/CSV parsers (ZERO HA imports)
├── const.py          # Constants & defaults (ZERO HA imports)
├── exceptions.py     # Typed exceptions (ZERO HA imports)
├── models.py         # Typed dataclasses & enums (ZERO HA imports)
├── statistics.py     # Pure 30-day stats & anti-double-counting planner (ZERO HA imports)
├── config_flow.py    # HA ConfigFlow, ReauthFlow, OptionsFlow
├── coordinator.py    # HA DataUpdateCoordinator + Recorder external statistics sync
├── diagnostics.py    # PII-redacted HA diagnostics
├── sensor.py         # HA Sensor entities (has_entity_name = True + RestoreSensor)
├── manifest.json     # domain="mymeter", dependencies=["recorder"], requirements=[]
├── strings.json
├── translations/en.json
└── brand/            # HA 2026.3+ local brand assets (icon, logo, dark_*, @2x PNGs)
scripts/
└── verify_portal.py  # Standalone plain-Python live verifier (no HA required)
tests/                # Offline unit + shimmed HA integration tests + opt-in live test
```

### Key Boundary Rule
- **Keep `api.py`, `const.py`, `exceptions.py`, `models.py`, and `statistics.py` 100% free of `homeassistant.*` imports** and third-party packages beyond `aiohttp`.
- Keep top-level `homeassistant.*` imports in `__init__.py` inside `if TYPE_CHECKING:` or function scope so `from custom_components.mymeter.api import MyMeterClient` works in plain Python environments without Home Assistant installed.
- Never add extra PyPI `requirements` to `manifest.json` unless strictly unavoidable.

---

## 2. MyMeter Protocol Quirks (Do Not Regress!)

> **Verified portal version:** Developed and verified against **MyMeter `v10.9.1.3`** (ASP.NET Core MVC web portal by Accelerated Innovations / VertexOne). If a future portal upgrade changes markup or endpoints, update this version note alongside the parser changes.

1. **HTTP 200 Login Errors**: `/Home/Login` returns HTTP `200` even on bad credentials, with JSON `{"AjaxResults": [], "Data": {"LoginErrorMessage": "..."}}`. Always inspect `Data` for `LoginErrorMessage`, `SecretQuestionError`, `RecaptchaOnLogin`, and `PasswordExpiredModalData`.
2. **ASP.NET CSRF Token**: Every `POST` requires `__RequestVerificationToken` extracted from the preceding HTML/AJAX form, paired with the session cookies (`MM_SID`, `__RequestVerificationToken`). Use a dedicated `aiohttp.ClientSession` (`CookieJar`) per config entry.
3. **Post-Login `LoginActions` Sync**: Portals often redirect to `/Integration/LoginActions` with `var actionCount = N;` and expect `POST /Integration/LoadIntegrationData` (`taskId=0..N-1`) + `GET /Integration/LoginActionsComplete`. Skip during fast config-flow validation; run concurrently during scheduled refreshes.
4. **Contiguous `ColumnOptions[0..N]` Indices**: ASP.NET MVC model binding stops binding `ColumnOptions` at the first missing index. Always emit contiguous `0, 1, 2, ...` indices in `/Usage/Download`.
5. **UTC-Midnight Boundary Shift**: `/Usage/Download` shifts `Start`/`End` boundaries by the local UTC offset. Always pad queries by `±CSV_BOUNDARY_PAD_DAYS` (1 day) and filter strictly in Python.
6. **CSV vs. Green Button XML**: Always use CSV (`SelectedFormat=2`), NOT Green Button XML (`SelectedFormat=1`), because MyMeter's Green Button serializer truncates decimal water readings to integers. CSV is also stateless (unlike `/Dashboard/Chart/`, which mutates the user's saved chart settings).
7. **Chronological DST Fall-Back Handling**: CSV timestamps are local wall-clock strings without UTC offsets. Parse chronologically and assign `fold=1` only when an identical/backward local timestamp falls inside an ambiguous DST transition.
8. **Subpath-Hosted Portals & Dynamic Units**: Always preserve any URL subpath prefix in `portal_url`, enforce `https://`, and detect volume units dynamically from the CSV header (`gal`, `CCF`, `ft³`, `m³`, `L`).
9. **Best-Effort Billing/Widgets**: `/ManageAccounts`, `/ManageAccounts/Transactions`, and `/Dashboard/WidgetOverlay` may be disabled on some utilities. Treat failures there as non-fatal.

---

## 3. Backfill & Anti-Double-Counting Invariants (Critical)

- **Single source of truth**: Home Assistant Recorder's `mymeter:<slug>_<id>_<service>_hourly_usage` cumulative `sum` is authoritative for both the Energy Dashboard and `water_meter_reading`.
- **Overwrite-only incremental sync**: `plan_incremental_upsert()` enforces a 7-day overlap window (`RECORDER_OVERLAP_DAYS = 7`) and anchors strictly **before** `upsert_points[0].timestamp_utc` using an unbounded lower bound (`1970-01-01 UTC`) so multi-week gaps never reset the anchor to `0.0`.
- **Truncated-response abort guard**: If `max(fetched_ts) < last_recorded_ts`, abort the Recorder write completely to prevent mid-history discontinuities.
- **Deduplicate keep-last, never sum**: Duplicate rows for the same UTC hour keep the last value.
- **Independent cost anchoring**: `cost_statistic_id` anchors to its own prior Recorder `sum`, so changing `water_cost` in Options never creates a retroactive dollar spike.
- **Monotonic sensor clamp**: `MyMeterCumulativeWaterSensor` (`RestoreSensor`) clamps `max(last_reported, cumulative_usage)` so minor downward utility revisions never trigger false `TOTAL_INCREASING` resets.
- **30-day statistics**: Always exclude an in-progress trailing local calendar day (`max_hour < 23`) so averages aren't dragged down.

---

## 4. Privacy & Public-Repository Rules

- **NEVER commit `secrets.json`** or any real portal URLs, emails, passwords, street addresses, customer names, account numbers, or meter numbers.
- **NEVER hardcode utility/municipality names or URLs** — keep the codebase 100% generic.
- Keep all test fixtures in `tests/` synthetic (`mymeter.example-utility.gov`, `demo@example.com`, `10020030`, `9990001-000123456`).
- Never log credentials, cookies, CSRF tokens, or raw HTML containing PII even at `DEBUG` level.
- Keep `diagnostics.py` redacting all identifying fields (`TO_REDACT`).

---

## 5. Development & Verification Commands

```bash
# Offline unit & integration tests (fast, no HA install required)
pytest

# Linting, formatting, and type checks
ruff check .
ruff format --check .
mypy

# Standalone live verification against a portal (uses gitignored secrets.json)
python scripts/verify_portal.py --secrets secrets.json

# Opt-in live pytest smoke test (skipped by default)
pytest -m live
```

When adding or modifying sensors, ensure every `translation_key` in `sensor.py` exists in both `custom_components/mymeter/strings.json` and `custom_components/mymeter/translations/en.json` (verified by `tests/test_sensor.py`).
