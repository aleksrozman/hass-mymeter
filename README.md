# hass-mymeter

[![Home Assistant Marketplace][marketplace-badge]][marketplace]
[![License: MIT][license-badge]](LICENSE)

A **Home Assistant** custom integration for utility customer portals powered by **MyMeter** (Accelerated Innovations / VertexOne). It pulls hourly water usage, computes rolling 30-day consumption statistics, backfills historical hourly data for the Home Assistant Energy Dashboard, and exposes optional billing sensors when supported by your portal.

> **Disclaimer:** This project is **not affiliated with, endorsed by, or coordinated with VertexOne, Accelerated Innovations, or any utility or municipality**. It is an independent, community-maintained component built to fill a gap where no formal API exists and Green Button Data / Green Button Connect is not available (or lacks usable decimal precision) on MyMeter web portals. Because it relies on an undocumented web portal interface, portal changes may break compatibility without notice.

---

## Supported Meters & Utilities

- **MyMeter portal version:** Developed and tested against **MyMeter `v10.9.1.3`** (shown in the portal footer as `v10.9.1.3 Powered By: My Meter`). Other `v10.x` deployments should generally be compatible.
- **Meter types:** Currently built and tested for **water meters**. Because I only have access to a water-only MyMeter dashboard (my electricity is provided by Evergy and tracked using Home Assistant's built-in [Opower](https://www.home-assistant.io/integrations/opower/) integration), electric and gas MyMeter portals have not been tested yet — pull requests are welcome.
- **Some portals:**
  - **Lawrence, Kansas** ([https://utilitybilling.lawrenceks.gov](https://utilitybilling.lawrenceks.gov))
  - **Independence, MO** ([https://indepmo.portal.mymeter.co](https://indepmo.portal.mymeter.co)) — expected to work
  - Other utility customer portals running MyMeter should work by entering their HTTPS base URL during setup.

---

## Features

- **Utility-agnostic**: Works with any HTTPS MyMeter customer portal — simply provide your utility's portal URL, credentials, and timezone during setup.
- **Fast, idempotent historical backfill**: Backfills multi-year hourly usage into Home Assistant Recorder external statistics (`mymeter:<portal>_<meter>_water_hourly_usage` and `_hourly_cost`) without double-counting on restarts or refreshes.
- **7-day revision window**: Refreshes every 12 hours and safely overwrites the trailing 7 days from a verified pre-overlap anchor so delayed utility estimates and revisions propagate cleanly without drift.
- **Modern Home Assistant design**: Uses `has_entity_name = True`, translation keys, bundled local brand icons/logos (Home Assistant 2026.3+), Reauthentication flow (halting polling on invalid credentials to avoid portal lockouts), per-entry isolated cookie sessions, and PII-redacted diagnostics.
- **Zero extra runtime dependencies**: Built purely on Home Assistant's bundled `aiohttp` and Python stdlib.

### Entities Provided

Each discovered water meter creates a device (`Water Meter <number>`) with:

| Sensor | Description |
|---|---|
| **Last water meter reading** | Monotonic cumulative consumption backed by Recorder + `RestoreSensor` (`TOTAL_INCREASING`) |
| **Average usage weekdays over last 30 days** | Mean daily usage across Mon–Fri over the last 30 complete days |
| **Average usage weekends over last 30 days** | Mean daily usage across Sat–Sun over the last 30 complete days |
| **Average usage over last 30 days** | Mean daily usage across all days over the last 30 complete days |
| **Highest usage over last 30 days** | Peak single-day usage over the last 30 complete days |
| **Date of highest usage over last 30 days** | Calendar date of that peak day |
| **Latest daily usage** | Total consumption on the most recent complete calendar day |
| **Usage since last bill** | Usage accumulated since the previous billing period ended |

When your utility portal exposes billing information (`/ManageAccounts`), the integration also provides:

- **Current balance**
- **Bill due date**
- **Last bill usage**
- **Last bill amount**

Volume units (`gal`, `CCF`, `ft³`, `m³`, `L`) are detected automatically from the portal export, and monetary sensors use your Home Assistant currency.

---

## Installation & Deployment

### Option 1: Home Assistant Marketplace (Recommended)

Install directly using Home Assistant's built-in [Marketplace](https://www.home-assistant.io/integrations/marketplace/#installing-a-repository) (formerly HACS):

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=aleksrozman&repository=hass-mymeter&category=integration)

Or add it manually in Home Assistant:

1. Go to **Settings → Marketplace** in Home Assistant.
2. In the upper-right corner, select **Add from link** (if prompted, connect your GitHub account to add custom repositories).
3. Under **GitHub link**, enter `https://github.com/aleksrozman/hass-mymeter` (or `aleksrozman/hass-mymeter`) and select **Add** (if prompted for **Type**, select **Integration**).
4. Select **MyMeter** in the list to open its repository page, select **Install**, and confirm.
5. If Home Assistant opens the integration setup dialog immediately, proceed to configure it below. If a repair under **Settings → System → Repairs** asks for a restart, restart Home Assistant first, then go to **Settings → Devices & services → + Add integration** and search for **MyMeter**.
6. Enter your portal details:
   - **Portal URL**: Your utility's MyMeter HTTPS URL (e.g., `https://mymeter.example-utility.gov`).
   - **Username** & **Password**: Your portal login.
   - **Portal Timezone**: IANA timezone of the utility portal (defaults to your Home Assistant timezone).
7. On the **Select Accounts & Meters** screen, choose which discovered accounts/meters from your utility you want to add (all are pre-selected by default). The integration automatically reads your utility's friendly name from the portal for device and Energy Dashboard labels.

### Option 2: Manual Installation

1. Copy the `custom_components/mymeter` folder into your Home Assistant `<config>/custom_components/mymeter` directory.
2. **Restart Home Assistant**.
3. Add **MyMeter** via **Settings → Devices & services → + Add integration**.

### Configuring Water Cost

1. Open **Settings → Devices & services → MyMeter** and click **Configure**.
2. Enter your **Water Cost** per **1,000 gallons** (or per 1,000 liters / per 1 `CCF`, `ft³`, or `m³` depending on your utility's unit). Leave at `0` to disable cost tracking.
3. Changing the rate only applies to newly recorded hours and will not retroactively skew historical cost totals.

### Adding to the Home Assistant Energy Dashboard

> **Important:** To get accurate hour-by-hour bars and avoid double-counting, select the **external statistic** (`MyMeter Water Meter <number> Hourly Consumption` and `MyMeter Water Meter <number> Hourly Cost`) — **do not** select the `Last water meter reading` sensor (which updates only on 12-hour polls).

1. Go to **Settings → Dashboards → Energy**.
2. Under **Water consumption**, click **Add water source**.
3. Select **MyMeter Water Meter `<number>` Hourly Consumption**.
4. Optionally select **Use an entity tracking the total costs** and choose **MyMeter Water Meter `<number>` Hourly Cost**.

---

## Updating

- **Via Home Assistant Marketplace**: The Marketplace creates an update entity for each installed repository. When a new release is available, it appears under **Settings → Updates** alongside Home Assistant updates. Install it from there and restart Home Assistant when prompted by Repairs.
- **Manual**: Replace `<config>/custom_components/mymeter` with the latest version and restart Home Assistant.
- **Deploying a new release (maintainers)**:
  - **Automated (default):** Pushing changes under `custom_components/mymeter/`, `hacs.json`, or `pyproject.toml` to `main`/`master` triggers [`.github/workflows/release.yml`](.github/workflows/release.yml), which runs `ruff`, `mypy`, and `pytest`, increments the semantic version (`fix:`/other → patch, `feat:` → minor, `BREAKING CHANGE:` or `!:` → major; initial untagged repo releases `v0.1.0`), updates `manifest.json` and `pyproject.toml`, tags `vX.Y.Z`, and publishes a GitHub Release with categorized release notes. Include `[skip release]` in a commit message to skip cutting a release on that push.
  - **Manual:** Run the **Release** workflow manually from the GitHub Actions tab (`workflow_dispatch`) to choose `auto`, `patch`, `minor`, `major`, an explicit version, or mark a pre-release. The Home Assistant Marketplace reads `hacs.json` and surfaces new GitHub releases under **Settings → Updates**.

---

## Local Python Verification & Testing (No Home Assistant Required)

The core client (`api.py`), models (`models.py`), and statistics engine (`statistics.py`) have **zero Home Assistant imports**, so you can verify everything locally in plain Python before deploying to Home Assistant.

### 1. Set Up Local Environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Run Offline Unit & Integration Tests

```bash
pytest
ruff check .
ruff format --check .
mypy
```

All default tests run offline against synthetic, PII-free fixtures (covering login flows, CSRF handling, DST transitions, chunked backfill, anti-double-counting overwrites, config/reauth/options flows, sensors, brand asset validation, and diagnostics redaction).

### 3. Verify Live Against Your Portal Locally

1. Copy the sample secrets file (`secrets.json` is gitignored and must **never** be committed):

   ```bash
   cp secrets.json.example secrets.json
   ```

2. Edit `secrets.json` with your portal URL, credentials, and optional timezone:

   ```json
   {
     "url": "https://mymeter.example-utility.gov",
     "username": "user@example.com",
     "password": "your-portal-password",
     "timezone": "America/Chicago"
   }
   ```

3. Run the standalone CLI verifier (tests login, sync tasks, meter discovery, CSV download, 30-day statistics, billing, and a 7-day incremental overlap idempotency check proving `0.00` drift):

   ```bash
   python scripts/verify_portal.py --secrets secrets.json
   # Optional: test full multi-year backfill and cost calculation
   python scripts/verify_portal.py --secrets secrets.json --full-backfill --water-cost 7.50
   ```

4. Optionally run the live pytest smoke test:

   ```bash
   pytest -m live
   ```

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) for architecture notes, protocol quirks, and PR guidelines.

[marketplace]: https://www.home-assistant.io/integrations/marketplace/
[marketplace-badge]: https://img.shields.io/badge/Home%20Assistant-Marketplace-41BDF5.svg?style=for-the-badge
[license-badge]: https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge
