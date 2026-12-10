"""Tests for adaptive polling (an option, off by default).

With it on, the EV coordinator polls every 2 minutes for 15 minutes after the
car is plugged in or unplugged or E.ON changes its plan, and at the scan
interval the rest of the time - never slower, as the burst only starts once a
poll sees the change. With it off, nothing changes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util
from test_auth_and_coordinator import _ev, make_coord  # noqa: F401

from custom_components.eon_next_home.const import (
    CONF_ADAPTIVE_POLLING,
    CONF_SCAN_INTERVAL,
)

START = datetime(2026, 12, 4, 18, 0, tzinfo=dt_util.UTC)
SLOT = {
    "start": "2026-12-05T01:30:00+00:00",
    "end": "2026-12-05T04:00:00+00:00",
    "type": "SMART",
    "energyAddedKwh": "-14.8",
}


def _snapshot(state="SMART_CONTROL_CAPABLE", slots=()):
    ev = _ev("DEV1")
    ev["status"] = {"current": "LIVE", "currentState": state, "isSuspended": False}
    return {"devices": [ev], "flexPlannedDispatches": list(slots)}


async def _poll(coord, snapshot, when):
    coord.device_id = "DEV1"
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=snapshot)),
        patch("homeassistant.util.dt.utcnow", return_value=when),
    ):
        await coord._async_update_data()
    return coord.update_interval


def _minutes(n):
    return timedelta(minutes=n)


async def test_off_by_default_nothing_changes(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15})
    assert coord._adaptive is False
    assert await _poll(coord, _snapshot("NONE"), START) == _minutes(15)
    assert await _poll(
        coord, _snapshot(slots=[SLOT]), START + _minutes(15)
    ) == _minutes(15)
    assert coord._last_seen is None


async def test_plugging_in_polls_quickly_then_settles(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    # Nothing plugged in, nothing planned: the scan interval, never slower
    assert await _poll(coord, _snapshot("NONE"), START) == _minutes(15)
    # Plugged in: every 2 minutes...
    assert await _poll(
        coord, _snapshot("SMART_CONTROL_CAPABLE"), START + _minutes(15)
    ) == _minutes(2)
    # ...including when E.ON's plan arrives, which starts the 15 minutes again
    assert await _poll(
        coord, _snapshot(slots=[SLOT]), START + _minutes(17)
    ) == _minutes(2)
    assert await _poll(
        coord, _snapshot(slots=[SLOT]), START + _minutes(31)
    ) == _minutes(2)
    # 15 minutes with no change: back to the scan interval (still plugged in)
    assert await _poll(
        coord, _snapshot(slots=[SLOT]), START + _minutes(32)
    ) == _minutes(15)
    # Unplugged: quick again for a while, then the scan interval
    assert await _poll(coord, _snapshot("NONE"), START + _minutes(47)) == _minutes(2)
    assert await _poll(coord, _snapshot("NONE"), START + _minutes(62)) == _minutes(15)


async def test_the_first_poll_is_not_a_change(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    assert await _poll(coord, _snapshot(slots=[SLOT]), START) == _minutes(15)
    assert coord._busy_until is None


async def test_a_moved_slot_counts_as_a_new_plan(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    await _poll(coord, _snapshot(slots=[SLOT]), START)
    moved = {**SLOT, "end": "2026-12-05T04:30:00+00:00"}
    assert await _poll(
        coord, _snapshot(slots=[moved]), START + _minutes(15)
    ) == _minutes(2)
    earlier = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    await _poll(earlier, _snapshot(slots=[SLOT]), START)
    started_earlier = {**SLOT, "start": "2026-12-05T00:30:00+00:00"}
    assert await _poll(
        earlier, _snapshot(slots=[started_earlier]), START + _minutes(15)
    ) == _minutes(2)
    # The same plan with a different energy figure isn't a change
    coord2 = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    await _poll(coord2, _snapshot(slots=[SLOT]), START)
    assert await _poll(
        coord2,
        _snapshot(slots=[{**SLOT, "energyAddedKwh": "-9"}]),
        START + _minutes(15),
    ) == _minutes(15)


@pytest.mark.parametrize("scan", [2, 15, 45, 90])
@pytest.mark.parametrize(
    "snapshot",
    [
        _snapshot("NONE"),
        _snapshot("SMART_CONTROL_CAPABLE"),
        _snapshot("smart_control_in_progress", slots=[SLOT]),
        {"devices": [{**_ev("DEV1"), "status": None}], "flexPlannedDispatches": []},
    ],
    ids=["unplugged", "plugged in", "charging", "no status"],
)
async def test_without_a_change_it_is_the_scan_interval(
    make_coord, scan, snapshot
) -> None:
    # Never slower than the scan interval, plugged in or not: the 2-minute burst
    # only starts once a poll sees the change, so a slower idle poll would
    # delay a newly plugged-in car's plan
    coord = make_coord(options={CONF_SCAN_INTERVAL: scan, CONF_ADAPTIVE_POLLING: True})
    assert await _poll(coord, snapshot, START) == _minutes(scan)
    assert await _poll(coord, snapshot, START + _minutes(scan)) == _minutes(scan)


async def test_a_scan_interval_of_2_minutes_stays_2_when_busy(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 2, CONF_ADAPTIVE_POLLING: True})
    await _poll(coord, _snapshot("NONE"), START)
    assert await _poll(coord, _snapshot(), START + _minutes(2)) == _minutes(2)


async def test_busy_polling_ends_exactly_after_15_minutes(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    await _poll(coord, _snapshot("NONE"), START)
    await _poll(coord, _snapshot(), START + _minutes(1))
    assert coord._busy_until == START + _minutes(16)
    assert await _poll(
        coord, _snapshot(), START + _minutes(16) - timedelta(seconds=1)
    ) == _minutes(2)
    assert await _poll(coord, _snapshot(), START + _minutes(16)) == _minutes(15)


async def test_the_interval_is_only_logged_when_it_changes(make_coord, caplog) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    with caplog.at_level("DEBUG", logger="custom_components.eon_next_home.coordinator"):
        await _poll(coord, _snapshot(), START)
        await _poll(coord, _snapshot("NONE"), START + _minutes(15))
        await _poll(coord, _snapshot("NONE"), START + _minutes(17))
        await _poll(coord, _snapshot("NONE"), START + _minutes(40))
    messages = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Adaptive polling")
    ]
    assert messages == [
        "Adaptive polling: next E.ON Next poll in 0:02:00",
        "Adaptive polling: next E.ON Next poll in 0:15:00",
    ]


async def test_the_option_is_offered_and_saved(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.eon_next_home.const import DOMAIN

    entry = MockConfigEntry(
        domain=DOMAIN, data={"account_number": "A-1"}, options={CONF_SCAN_INTERVAL: 10}
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.eon_next_home.async_setup_entry",
        AsyncMock(return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        schema = result["data_schema"]({})
        assert schema == {
            CONF_SCAN_INTERVAL: 10,
            CONF_ADAPTIVE_POLLING: False,
            "consumption_storage": "hourly",
        }
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL: 10,
                CONF_ADAPTIVE_POLLING: True,
                "consumption_storage": "half_hourly",
            },
        )
    assert entry.options == {
        CONF_SCAN_INTERVAL: 10,
        CONF_ADAPTIVE_POLLING: True,
        "consumption_storage": "half_hourly",
    }

    with patch(
        "custom_components.eon_next_home.async_setup_entry",
        AsyncMock(return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["data_schema"]({}) == {
        CONF_SCAN_INTERVAL: 10,
        CONF_ADAPTIVE_POLLING: True,
        "consumption_storage": "half_hourly",
    }
