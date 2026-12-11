"""Tests for keeping the last data through a brief, known E.ON error.

The EV poll, tariffs and meter-reading import keep their last data when E.ON
rate-limits them; the charging history also when E.ON briefly has no car while
switching which one it smart-charges. Only one missed scheduled poll is ridden
out.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_energy_units import _consumption, _entry, _tariff_coordinator

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import (
    CONF_STATISTICS_VERSION,
    CONSUMPTION_CHECK_INTERVAL,
    CONSUMPTION_RETRY_INTERVAL,
    DOMAIN,
    STATISTICS_VERSION,
)
from custom_components.eon_next_home.history import EonNextChargingHistoryCoordinator

T0 = datetime(2026, 12, 6, 16, 45, tzinfo=UTC)
NOW = "homeassistant.util.dt.utcnow"
RATE_LIMITED = UpdateFailed(
    "GraphQL errors: Too many requests. (There were too many requests. Please try again later.)"
)
NO_DEVICE = UpdateFailed(
    "GraphQL errors: Unable to find device for given account. (We were unable to find a device "
    "for the given account. Please check that the account number (and property ID) is correct.)"
)
OFFLINE = UpdateFailed("Cannot connect to E.ON Next: Connection refused")
SNAPSHOT = {"devices": [{"id": "DEV1"}]}


@pytest.fixture
async def ev(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-1",
        data={
            "account_number": "A-1",
            "api_key": "k",
            "token": "t",
            "token_expiry": int(time.time()) + 10_000,
        },
        options={"scan_interval": 15},
    )
    entry.add_to_hass(hass)
    c = coord_mod.EonNextEVCoordinator(hass, entry)
    yield c
    await c._session.close()


async def _poll(coordinator, at, result):
    """One refresh at this time, the fetch returning or raising `result`."""
    fetch = (
        AsyncMock(side_effect=result)
        if isinstance(result, Exception)
        else AsyncMock(return_value=result)
    )
    with patch.object(coordinator, "_async_fetch", fetch), patch(NOW, return_value=at):
        await coordinator.async_refresh()


# ── The EV poll ────────────────────────────────────────────────────────────────


async def test_a_rate_limit_keeps_the_last_data(ev, caplog) -> None:
    caplog.set_level(
        logging.DEBUG, logger="custom_components.eon_next_home.coordinator"
    )
    await _poll(ev, T0, SNAPSHOT)
    await _poll(ev, T0 + timedelta(minutes=15), RATE_LIMITED)
    assert ev.last_update_success
    assert ev.data is SNAPSHOT
    assert f"Keeping the last E.ON Next data through: {RATE_LIMITED}" in caplog.messages


async def test_a_rate_limit_on_the_first_poll_is_a_failure(ev) -> None:
    await _poll(ev, T0, RATE_LIMITED)
    assert not ev.last_update_success
    assert ev.data is None


async def test_data_from_anywhere_but_a_poll_is_not_kept(ev) -> None:
    # e.g. shown by a write before any poll worked: how old it is isn't known
    ev.async_set_updated_data(SNAPSHOT)
    with (
        patch.object(ev, "_async_fetch", AsyncMock(side_effect=RATE_LIMITED)),
        patch(NOW, return_value=T0),
        pytest.raises(UpdateFailed),
    ):
        await ev._async_update_data()


async def test_other_errors_still_fail(ev) -> None:
    await _poll(ev, T0, SNAPSHOT)
    for err in (OFFLINE, NO_DEVICE):
        await _poll(ev, T0 + timedelta(minutes=1), err)
        assert not ev.last_update_success


async def test_a_lost_sign_in_is_not_ridden_out(ev) -> None:
    await _poll(ev, T0, SNAPSHOT)
    with (
        patch.object(
            ev, "_async_fetch", AsyncMock(side_effect=ConfigEntryAuthFailed("expired"))
        ),
        patch(NOW, return_value=T0 + timedelta(minutes=1)),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await ev._async_update_data()


@pytest.mark.parametrize(("minutes", "kept"), [(29, True), (30, False), (45, False)])
async def test_only_one_missed_poll_is_ridden_out(ev, minutes, kept) -> None:
    await _poll(ev, T0, SNAPSHOT)
    await _poll(ev, T0 + timedelta(minutes=minutes), RATE_LIMITED)
    assert ev.last_update_success is kept


async def test_a_kept_poll_is_not_a_good_one(ev) -> None:
    # The second rate limit is judged from the last poll that worked
    await _poll(ev, T0, SNAPSHOT)
    await _poll(ev, T0 + timedelta(minutes=15), RATE_LIMITED)
    await _poll(ev, T0 + timedelta(minutes=30), RATE_LIMITED)
    assert not ev.last_update_success


async def test_a_good_poll_starts_the_count_again(ev) -> None:
    await _poll(ev, T0, SNAPSHOT)
    await _poll(ev, T0 + timedelta(minutes=15), {"devices": []})
    await _poll(ev, T0 + timedelta(minutes=44), RATE_LIMITED)
    assert ev.last_update_success
    assert ev.data == {"devices": []}


async def test_the_users_scan_interval_sets_the_limit(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-2",
        data={
            "account_number": "A-2",
            "api_key": "k",
            "token": "t",
            "token_expiry": int(time.time()) + 10_000,
        },
        options={"scan_interval": 5},
    )
    entry.add_to_hass(hass)
    ev = coord_mod.EonNextEVCoordinator(hass, entry)
    try:
        await _poll(ev, T0, SNAPSHOT)
        await _poll(ev, T0 + timedelta(minutes=9), RATE_LIMITED)
        assert ev.last_update_success
        await _poll(ev, T0 + timedelta(minutes=10), RATE_LIMITED)
        assert not ev.last_update_success
    finally:
        await ev._session.close()


async def test_the_poll_itself_is_unchanged(ev) -> None:
    # _async_update_data still runs the real fetch: a failure there is raised as before
    with (
        patch.object(ev, "async_graphql_query", AsyncMock(side_effect=OFFLINE)),
        pytest.raises(UpdateFailed),
    ):
        await ev._async_update_data()


# ── Charging history ───────────────────────────────────────────────────────────


async def _history_poll(history, ev, at, result):
    query = (
        AsyncMock(side_effect=result)
        if isinstance(result, Exception)
        else AsyncMock(return_value=result)
    )
    with patch.object(ev, "async_graphql_query", query), patch(NOW, return_value=at):
        await history.async_refresh()


@pytest.mark.parametrize("err", [NO_DEVICE, RATE_LIMITED])
async def test_history_keeps_its_data_through_a_car_switch_or_rate_limit(
    hass, ev, err
) -> None:
    history = EonNextChargingHistoryCoordinator(hass, ev)
    await _history_poll(history, ev, T0, {"devices": [], "completedDispatches": []})
    shown = history.data
    await _history_poll(history, ev, T0 + timedelta(minutes=30), err)
    assert history.last_update_success
    assert history.data is shown


async def test_history_still_fails_on_other_errors(hass, ev) -> None:
    history = EonNextChargingHistoryCoordinator(hass, ev)
    await _history_poll(history, ev, T0, {"devices": [], "completedDispatches": []})
    await _history_poll(history, ev, T0 + timedelta(minutes=30), OFFLINE)
    assert not history.last_update_success


async def test_history_with_no_car_from_the_start_is_a_failure(hass, ev) -> None:
    history = EonNextChargingHistoryCoordinator(hass, ev)
    await _history_poll(history, ev, T0, NO_DEVICE)
    assert not history.last_update_success


@pytest.mark.parametrize(("minutes", "kept"), [(59, True), (60, False)])
async def test_history_rides_out_one_missed_poll(hass, ev, minutes, kept) -> None:
    # Charging history polls every 30 minutes
    history = EonNextChargingHistoryCoordinator(hass, ev)
    await _history_poll(history, ev, T0, {"devices": [], "completedDispatches": []})
    await _history_poll(history, ev, T0 + timedelta(minutes=minutes), NO_DEVICE)
    assert history.last_update_success is kept


# ── Tariffs and meter readings ─────────────────────────────────────────────────

TARIFFS_REPLY = {
    "account": {
        "properties": [{"id": "42"}],
        "electricityAgreements": [],
        "gasAgreements": [],
    }
}


async def _tariff_poll(tariffs, at, result):
    if isinstance(result, Exception):
        tariffs._ev.async_graphql_query = AsyncMock(side_effect=result)
    else:
        tariffs._ev.async_graphql_query = AsyncMock(return_value=result)
    with patch(NOW, return_value=at):
        await tariffs.async_refresh()


async def test_tariffs_keep_their_data_through_a_rate_limit(hass) -> None:
    tariffs = _tariff_coordinator(hass)
    await _tariff_poll(tariffs, T0, TARIFFS_REPLY)
    shown = tariffs.data
    await _tariff_poll(tariffs, T0 + timedelta(hours=1), RATE_LIMITED)
    assert tariffs.last_update_success
    assert tariffs.data is shown
    assert tariffs.property_ids == ["42"]


@pytest.mark.parametrize(("minutes", "kept"), [(119, True), (120, False)])
async def test_tariffs_ride_out_one_missed_hourly_poll(hass, minutes, kept) -> None:
    tariffs = _tariff_coordinator(hass)
    await _tariff_poll(tariffs, T0, TARIFFS_REPLY)
    await _tariff_poll(tariffs, T0 + timedelta(minutes=minutes), RATE_LIMITED)
    assert tariffs.last_update_success is kept


@pytest.mark.parametrize("err", [OFFLINE, NO_DEVICE])
async def test_tariffs_still_fail_on_other_errors(hass, err) -> None:
    tariffs = _tariff_coordinator(hass)
    await _tariff_poll(tariffs, T0, TARIFFS_REPLY)
    await _tariff_poll(tariffs, T0 + timedelta(minutes=1), err)
    assert not tariffs.last_update_success


async def test_tariffs_rate_limited_from_the_start_fail(hass) -> None:
    tariffs = _tariff_coordinator(hass)
    await _tariff_poll(tariffs, T0, RATE_LIMITED)
    assert not tariffs.last_update_success


def _readings(hass):
    entry = _entry(hass, **{CONF_STATISTICS_VERSION: STATISTICS_VERSION})
    return _consumption(
        hass, entry=entry, tariffs_data={"electricity": object(), "gas": object()}
    )


async def _readings_poll(readings, at, results):
    """One import, each fuel's import returning or raising its entry in `results`."""

    async def fake(fuel, full):
        if isinstance(results[fuel], Exception):
            raise results[fuel]
        return results[fuel]

    readings._async_import_fuel = AsyncMock(side_effect=fake)
    with patch(NOW, return_value=at):
        await readings.async_refresh()


async def test_readings_keep_their_data_through_a_rate_limit(hass) -> None:
    readings = _readings(hass)
    await _readings_poll(readings, T0, {"electricity": T0, "gas": T0})
    await _readings_poll(
        readings, T0 + timedelta(days=1), {"electricity": RATE_LIMITED, "gas": T0}
    )
    assert readings.last_update_success
    assert readings.data == {"electricity": T0, "gas": T0}
    # ...but the import still failed, for Readings Stale's last_import_succeeded
    assert readings.import_failed
    # ...and tries again in an hour, as after any failed import
    assert readings.update_interval == timedelta(minutes=CONSUMPTION_RETRY_INTERVAL)


async def test_a_fuel_imported_before_the_rate_limit_shows_its_new_readings(
    hass,
) -> None:
    readings = _readings(hass)
    await _readings_poll(readings, T0, {"electricity": T0, "gas": T0})
    later = T0 + timedelta(days=1)
    await _readings_poll(readings, later, {"electricity": later, "gas": RATE_LIMITED})
    assert readings.data == {"electricity": later, "gas": T0}


async def test_readings_go_back_to_waiting_till_due_after_a_good_import(hass) -> None:
    await hass.config.async_set_time_zone("Europe/London")
    readings = _readings(hass)
    await _readings_poll(readings, T0, {"electricity": T0, "gas": T0})
    await _readings_poll(
        readings, T0 + timedelta(days=1), {"electricity": RATE_LIMITED, "gas": T0}
    )
    await _readings_poll(
        readings, T0 + timedelta(days=1, hours=1), {"electricity": T0, "gas": T0}
    )
    # Readings reach 16:45 on 6 Dec, so the rest of that day was due at noon
    # on the 7th; at 17:45 it is still being waited for
    assert readings.update_interval == timedelta(minutes=CONSUMPTION_CHECK_INTERVAL)
    assert readings.import_failed is False
    # The count starts again from that import
    await _readings_poll(
        readings, T0 + timedelta(days=3), {"electricity": RATE_LIMITED, "gas": T0}
    )
    assert readings.last_update_success


@pytest.mark.parametrize(("hours", "kept"), [(47, True), (48, False)])
async def test_readings_ride_out_one_missed_daily_import(hass, hours, kept) -> None:
    readings = _readings(hass)
    await _readings_poll(readings, T0, {"electricity": T0, "gas": T0})
    await _readings_poll(
        readings, T0 + timedelta(hours=hours), {"electricity": RATE_LIMITED, "gas": T0}
    )
    assert readings.last_update_success is kept
    assert readings.update_interval == timedelta(minutes=CONSUMPTION_RETRY_INTERVAL)


async def test_readings_still_fail_on_other_errors(hass) -> None:
    readings = _readings(hass)
    await _readings_poll(readings, T0, {"electricity": T0, "gas": T0})
    await _readings_poll(
        readings, T0 + timedelta(days=1), {"electricity": OFFLINE, "gas": T0}
    )
    assert not readings.last_update_success
    assert readings.update_interval == timedelta(minutes=CONSUMPTION_RETRY_INTERVAL)


async def test_a_new_coordinator_has_not_failed_an_import(hass) -> None:
    assert _readings(hass).import_failed is False


async def test_a_failed_import_that_isnt_ridden_out_is_also_noted(hass) -> None:
    readings = _readings(hass)
    await _readings_poll(readings, T0, {"electricity": T0, "gas": T0})
    await _readings_poll(
        readings, T0 + timedelta(days=1), {"electricity": OFFLINE, "gas": T0}
    )
    assert readings.import_failed
