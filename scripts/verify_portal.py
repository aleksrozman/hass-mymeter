#!/usr/bin/env python3
"""Standalone local verification CLI for hass-mymeter (no Home Assistant required).

Usage:
    python scripts/verify_portal.py --secrets secrets.json
    python scripts/verify_portal.py --portal https://mymeter.example-utility.gov --secrets secrets.json
    python scripts/verify_portal.py --secrets secrets.json --full-backfill --water-cost 7.50
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp

# Ensure repository root is importable when executed directly as a script.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from custom_components.mymeter.api import MyMeterClient  # noqa: E402
from custom_components.mymeter.const import (  # noqa: E402
    INITIAL_BACKFILL_DAYS,
    RECORDER_OVERLAP_DAYS,
    STATS_LOOKBACK_DAYS,
)
from custom_components.mymeter.models import MeasurementUnit  # noqa: E402
from custom_components.mymeter.statistics import (  # noqa: E402
    compute_hourly_series,
    compute_meter_statistics,
    compute_usage_since_date,
    cost_per_native_unit,
    plan_incremental_upsert,
)


def _load_config(args: argparse.Namespace) -> tuple[str, str, str, str]:
    file_cfg: dict[str, str] = {}
    secrets_path = Path(args.secrets)
    if secrets_path.exists():
        file_cfg = json.loads(secrets_path.read_text(encoding="utf-8"))

    portal_url = (
        args.portal
        or os.environ.get("MYMETER_URL")
        or os.environ.get("MYMETER_PORTAL_URL")
        or file_cfg.get("url")
        or file_cfg.get("portal_url")
        or file_cfg.get("base_url")
    )
    username = args.username or os.environ.get("MYMETER_USERNAME") or file_cfg.get("username")
    password = args.password or os.environ.get("MYMETER_PASSWORD") or file_cfg.get("password")
    tz_name = (
        args.timezone
        or os.environ.get("MYMETER_TIMEZONE")
        or file_cfg.get("timezone")
        or "America/Chicago"
    )

    missing = [
        name
        for name, val in (
            ("url (--url/--portal or MYMETER_URL or secrets.json)", portal_url),
            ("username", username),
            ("password", password),
        )
        if not val
    ]
    if missing:
        raise SystemExit(f"Missing required configuration: {', '.join(missing)}")

    assert portal_url is not None
    assert username is not None
    assert password is not None
    return portal_url, username, password, tz_name


async def _run(args: argparse.Namespace) -> int:
    portal_url, username, password, tz_name = _load_config(args)
    tz = ZoneInfo(tz_name)
    today_local = datetime.now(tz).date()
    days = INITIAL_BACKFILL_DAYS if args.full_backfill else args.days
    start_date = today_local - timedelta(days=days)

    cookie_jar = aiohttp.CookieJar()
    async with aiohttp.ClientSession(cookie_jar=cookie_jar) as session:
        client = MyMeterClient(
            session=session,
            portal_url=portal_url,
            username=username,
            password=password,
            tz_name=tz_name,
        )

        print(f"Logging in to {client.base_url} (sync_actions={not args.skip_sync})...")
        await client.async_login(run_sync_actions=not args.skip_sync)
        print(f"  OK: authenticated (utility={client.utility_name or 'unknown'}).")

        print("Discovering properties and meters...")
        meters = await client.async_discover_meters()
        print(f"  OK: found {len(meters)} supported meter(s).")
        if not meters:
            return 1

        billing_map = await client.async_get_billing()
        print(f"  OK: billing accounts found: {len(billing_map)}.")

        for meter in meters:
            print("\n" + "=" * 68)
            meter_display = meter.meter_number if args.show_ids else f"***{meter.meter_number[-4:]}"
            print(
                f"Meter {meter_display} | service={meter.service_type.value} | "
                f"hourly={meter.hourly_available}"
            )

            unit, points = await client.async_get_hourly_usage(meter, start_date, today_local)
            if unit != MeasurementUnit.UNKNOWN:
                meter.unit = unit
            print(f"  Fetched {len(points)} hourly readings ({meter.unit.value})")
            if points:
                print(
                    f"  Range (UTC): {points[0].timestamp_utc.isoformat()} -> "
                    f"{points[-1].timestamp_utc.isoformat()}"
                )

            # 1) Simulate initial backfill
            initial_plan = plan_incremental_upsert(
                points, last_recorded_ts=None, overlap_days=RECORDER_OVERLAP_DAYS
            )
            rate = cost_per_native_unit(args.water_cost, meter.unit)
            initial_series = compute_hourly_series(
                initial_plan.upsert_points,
                anchor_usage_sum=0.0,
                anchor_cost_sum=0.0,
                cost_per_unit=rate,
            )
            full_usage_sum = initial_series[-1].usage_sum if initial_series else 0.0
            full_cost_sum = initial_series[-1].cost_sum if initial_series else 0.0

            # 2) Simulate a 7-day incremental overlap refresh to prove 0.00 double-counting drift
            if initial_series:
                last_ts = initial_series[-1].timestamp_utc
                inc_plan = plan_incremental_upsert(
                    points, last_recorded_ts=last_ts, overlap_days=RECORDER_OVERLAP_DAYS
                )
                assert inc_plan.should_write
                assert inc_plan.anchor_before_ts is not None
                prior_rows = [
                    row for row in initial_series if row.timestamp_utc < inc_plan.anchor_before_ts
                ]
                anchor_u = prior_rows[-1].usage_sum if prior_rows else 0.0
                anchor_c = prior_rows[-1].cost_sum if prior_rows else 0.0
                inc_series = compute_hourly_series(
                    inc_plan.upsert_points,
                    anchor_usage_sum=anchor_u,
                    anchor_cost_sum=anchor_c,
                    cost_per_unit=rate,
                )
                drift_u = abs(inc_series[-1].usage_sum - full_usage_sum)
                drift_c = abs(inc_series[-1].cost_sum - full_cost_sum)
                print(
                    f"  Idempotency check (7d overlap): usage_drift={drift_u:.6f}, "
                    f"cost_drift={drift_c:.6f} -> {'PASS' if drift_u < 1e-6 and drift_c < 1e-6 else 'FAIL'}"
                )
                if drift_u >= 1e-6 or drift_c >= 1e-6:
                    return 2

            stats = compute_meter_statistics(points, tz_name)
            billing = billing_map.get(meter.account_id)
            since_bill = await client.async_get_widget_usage_since_bill(meter.property_id)
            if since_bill is None and billing and billing.last_bill_end_date:
                since_bill = compute_usage_since_date(points, tz_name, billing.last_bill_end_date)

            print("\n  Projected Home Assistant Sensor Values:")
            print(
                f"    Last water meter reading                : {full_usage_sum:.2f} {meter.unit.value}"
            )
            print(
                f"    Average usage weekdays over last 30 days: {stats.average_usage_weekday} {meter.unit.value}"
            )
            print(
                f"    Average usage weekends over last 30 days: {stats.average_usage_weekend} {meter.unit.value}"
            )
            print(
                f"    Average usage over last 30 days         : {stats.average_usage_all} {meter.unit.value}"
            )
            print(
                f"    Highest usage over last 30 days         : {stats.highest_usage_all} {meter.unit.value}"
            )
            print(f"    Date of highest usage over last 30 days : {stats.highest_usage_all_time}")
            print(
                f"    Latest daily usage ({stats.latest_daily_date})     : {stats.latest_daily_usage} {meter.unit.value}"
            )
            print(f"    Usage since last bill                   : {since_bill} {meter.unit.value}")
            if billing:
                print(f"    Current balance                         : {billing.current_balance}")
                print(f"    Bill due date                           : {billing.bill_due_date}")
                print(
                    f"    Last bill usage                         : "
                    f"{billing.last_bill_usage} {billing.last_bill_usage_unit.value}"
                )
                print(f"    Last bill amount                        : {billing.last_bill_amount}")
            else:
                print("    Billing sensors                         : (not exposed by portal)")

    print("\nAll verification checks passed.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify hass-mymeter locally against a MyMeter portal without Home Assistant."
    )
    parser.add_argument("--secrets", default="secrets.json", help="Path to secrets.json file")
    parser.add_argument(
        "--url",
        "--portal",
        dest="portal",
        help="Portal base HTTPS URL (overrides secrets.json / env)",
    )
    parser.add_argument("--username", help="Portal username/email (overrides secrets.json / env)")
    parser.add_argument("--password", help="Portal password (overrides secrets.json / env)")
    parser.add_argument("--timezone", help="IANA timezone name (e.g. America/Chicago)")
    parser.add_argument(
        "--days",
        type=int,
        default=STATS_LOOKBACK_DAYS,
        help=f"Number of days to fetch (default: {STATS_LOOKBACK_DAYS})",
    )
    parser.add_argument(
        "--full-backfill",
        action="store_true",
        help="Fetch full backfill history (up to 3 years) instead of --days",
    )
    parser.add_argument(
        "--water-cost",
        type=float,
        default=0.0,
        help="Water cost per 1,000 gallons (or per native unit for CCF/m3)",
    )
    parser.add_argument(
        "--skip-sync",
        action="store_true",
        help="Skip /Integration/LoginActions background sync tasks",
    )
    parser.add_argument(
        "--show-ids",
        action="store_true",
        help="Display unmasked meter numbers in output",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
