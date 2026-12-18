"""Opt-in live integration smoke tests against a real MyMeter portal.

Skipped automatically in CI unless run explicitly with `pytest -m live` AND
both credentials (secrets.json or env vars) and portal URL are configured.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import pytest

from custom_components.mymeter.api import MyMeterClient
from custom_components.mymeter.const import RECORDER_OVERLAP_DAYS
from custom_components.mymeter.statistics import (
    compute_hourly_series,
    compute_meter_statistics,
    plan_incremental_upsert,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_live_config() -> tuple[str, str, str, str] | None:
    file_cfg: dict[str, str] = {}
    secrets_path = REPO_ROOT / "secrets.json"
    if secrets_path.exists():
        file_cfg = json.loads(secrets_path.read_text(encoding="utf-8"))

    portal_url = (
        os.environ.get("MYMETER_URL")
        or os.environ.get("MYMETER_PORTAL_URL")
        or file_cfg.get("url")
        or file_cfg.get("portal_url")
        or file_cfg.get("base_url")
    )
    username = os.environ.get("MYMETER_USERNAME") or file_cfg.get("username")
    password = os.environ.get("MYMETER_PASSWORD") or file_cfg.get("password")
    tz_name = os.environ.get("MYMETER_TIMEZONE") or file_cfg.get("timezone") or "America/Chicago"

    if not (portal_url and username and password):
        return None
    return portal_url, username, password, tz_name


@pytest.mark.live
async def test_live_portal_end_to_end_and_idempotency() -> None:
    """Verify login, discovery, 30d stats, and 7d overlap idempotency against a real portal."""
    cfg = _load_live_config()
    if cfg is None:
        pytest.skip("Live test requires MYMETER_PORTAL_URL and secrets.json / env credentials")

    portal_url, username, password, tz_name = cfg
    today_local = datetime.now(ZoneInfo(tz_name)).date()
    start_date = today_local - timedelta(days=32)

    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar()) as session:
        client = MyMeterClient(session, portal_url, username, password, tz_name)
        await client.async_login(run_sync_actions=True)
        meters = await client.async_discover_meters()
        assert meters, "Expected at least one meter on the live portal"

        unit, points = await client.async_get_hourly_usage(meters[0], start_date, today_local)
        assert points, "Expected hourly usage readings in the last 32 days"
        assert unit.value != "unknown"

        # Verify 30-day statistics compute cleanly
        stats = compute_meter_statistics(points, tz_name)
        assert stats.average_usage_all is not None
        assert stats.highest_usage_all is not None
        assert stats.highest_usage_all_time is not None

        # Verify 7-day incremental overlap produces 0.00 drift
        init_plan = plan_incremental_upsert(
            points, last_recorded_ts=None, overlap_days=RECORDER_OVERLAP_DAYS
        )
        init_series = compute_hourly_series(
            init_plan.upsert_points, anchor_usage_sum=0.0, anchor_cost_sum=0.0, cost_per_unit=0.01
        )
        inc_plan = plan_incremental_upsert(
            points,
            last_recorded_ts=init_series[-1].timestamp_utc,
            overlap_days=RECORDER_OVERLAP_DAYS,
        )
        assert inc_plan.should_write
        assert inc_plan.anchor_before_ts is not None
        prior = [s for s in init_series if s.timestamp_utc < inc_plan.anchor_before_ts]
        anchor_u = prior[-1].usage_sum if prior else 0.0
        anchor_c = prior[-1].cost_sum if prior else 0.0
        inc_series = compute_hourly_series(
            inc_plan.upsert_points,
            anchor_usage_sum=anchor_u,
            anchor_cost_sum=anchor_c,
            cost_per_unit=0.01,
        )
        assert abs(inc_series[-1].usage_sum - init_series[-1].usage_sum) < 1e-6
        assert abs(inc_series[-1].cost_sum - init_series[-1].cost_sum) < 1e-6
