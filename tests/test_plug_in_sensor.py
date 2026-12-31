"""Tests for the plug-in sensor option.

A sensor of the user's (the charger's cable or status sensor) that changes
when a car is plugged in or unplugged. A change polls E.ON at once and then
quickly for a while (see test_adaptive_polling for the polling itself).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CoreState
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from test_auth_and_coordinator import (  # noqa: F401
    FakeKraken,
    _integration_entry,
    _set_up,
    spied_sessions,
)
from test_energy import _no_sleep

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import CONF_PLUG_IN_SENSOR

SENSOR = "binary_sensor.charger_cable"
PLUG_IN = "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_plug_in_changed"


async def _set_up_with(hass, options, state="off"):
    entry = _integration_entry(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    if state is not None:
        hass.states.async_set(SENSOR, state)
    with patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep):
        assert await _set_up(hass, entry)
    return entry


@pytest.mark.parametrize(
    ("states", "polls"),
    [
        (["off", "on"], 1),  # plugged in
        (["on", "off"], 1),  # unplugged
        (["awaiting_start", "charging", "completed"], 2),  # a status sensor
        (["off", STATE_UNAVAILABLE, "off"], 0),  # lost its connection, no change
        (["off", STATE_UNAVAILABLE, STATE_UNKNOWN, "on"], 1),  # changed meanwhile
        ([STATE_UNAVAILABLE, "on"], 0),  # first known state after a restart
        ([STATE_UNAVAILABLE, "on", "off"], 1),
        ([None, "on"], 0),  # added after setup
        ([None, "on", "off"], 1),
        (["off", None, "off"], 0),  # removed and added again
    ],
)
async def test_what_counts_as_a_change_of_the_sensor(  # noqa: PLR0917
    recorder_mock, hass, enable_custom_integrations, spied_sessions, states, polls
) -> None:
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR}, states[0])
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        for state in states[1:]:
            if state is None:
                hass.states.async_remove(SENSOR)
            else:
                hass.states.async_set(SENSOR, state)
                # Attributes alone say nothing about the cable
                hass.states.async_set(SENSOR, state, {"updated": True})
            await hass.async_block_till_done()
    assert plug_in.await_count == polls
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("by_registry_id", [False, True])
async def test_a_renamed_sensor_is_still_followed(
    recorder_mock, hass, enable_custom_integrations, spied_sessions, by_registry_id
) -> None:
    registry = er.async_get(hass)
    sensor = registry.async_get_or_create(
        "binary_sensor", "test", "cable", suggested_object_id="charger_cable"
    )
    chosen = sensor.id if by_registry_id else SENSOR
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: chosen})

    # Something else about it changing isn't a rename
    registry.async_update_entity(SENSOR, name="Cable")
    await hass.async_block_till_done()
    assert entry.options[CONF_PLUG_IN_SENSOR] == chosen

    renamed = "binary_sensor.driveway_cable"
    fake = FakeKraken()
    with (
        patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep),
        patch.object(
            coord_mod.EonNextEVCoordinator,
            "async_graphql_query",
            new=lambda self, q, v=None: fake.query(self, q, v),
        ),
    ):
        registry.async_update_entity(SENSOR, new_entity_id=renamed)
        hass.states.async_set(renamed, "off")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options[CONF_PLUG_IN_SENSOR] == renamed
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        hass.states.async_set(renamed, "on")
        await hass.async_block_till_done()
    plug_in.assert_awaited_once()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_change_soon_after_a_poll_is_put_off_on_a_real_timer(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR})
    coordinator = entry.runtime_data.ev
    due = coordinator._last_poll_at + timedelta(minutes=2)
    with patch.object(
        coord_mod.EonNextEVCoordinator, "async_request_refresh", AsyncMock()
    ) as refresh:
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
        async_fire_time_changed(hass, due - timedelta(seconds=5))
        await hass.async_block_till_done()
        refresh.assert_not_awaited()
        async_fire_time_changed(hass, due + timedelta(seconds=5))
        await hass.async_block_till_done()
        refresh.assert_awaited_once()
    assert coordinator._deferred_poll is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_sensor_saved_by_its_registry_id_is_followed(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    # The entity picker can save the registry entry's ID, not the entity ID
    registry_id = (
        er.async_get(hass)
        .async_get_or_create(
            "binary_sensor", "test", "cable", suggested_object_id="charger_cable"
        )
        .id
    )
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: registry_id})
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
        plug_in.assert_awaited_once()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_registry_id_no_longer_there_follows_nothing(
    recorder_mock, hass, enable_custom_integrations, spied_sessions, caplog
) -> None:
    entry = await _set_up_with(
        hass, {CONF_PLUG_IN_SENSOR: "0123456789abcdef0123456789abcdef"}
    )
    assert "Plug-in sensor 0123456789abcdef0123456789abcdef not found" in caplog.text
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
        plug_in.assert_not_awaited()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_sensor_isnt_followed_once_unloaded(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR})
    await hass.config_entries.async_unload(entry.entry_id)
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
    plug_in.assert_not_awaited()


async def test_without_the_option_no_sensor_is_followed(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = await _set_up_with(hass, {})
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
    plug_in.assert_not_awaited()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_change_polls_at_once_then_every_2_minutes_then_settles(
    recorder_mock, hass, enable_custom_integrations, spied_sessions, freezer
) -> None:
    """End to end on Home Assistant's own timers, down to E.ON's (fake) answers."""
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR})
    fake = FakeKraken()
    polls = []
    note = coord_mod.EonNextEVCoordinator._note_poll_start

    def noted(self):
        polls.append(dt_util.utcnow())
        note(self)

    with (
        patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep),
        patch.object(
            coord_mod.EonNextEVCoordinator,
            "async_graphql_query",
            new=lambda self, q, v=None: fake.query(self, q, v),
        ),
        patch.object(coord_mod.EonNextEVCoordinator, "_note_poll_start", new=noted),
    ):
        freezer.tick(timedelta(minutes=3))
        plugged_in = dt_util.utcnow()
        hass.states.async_set(SENSOR, "on")
        for _ in range(68):
            await hass.async_block_till_done(wait_background_tasks=True)
            freezer.tick(timedelta(seconds=30))
            async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    minutes = [round((at - plugged_in).total_seconds() / 60) for at in polls]
    # Now, every 2 minutes for 15, then the 15-minute scan interval again
    assert minutes == [0, 2, 4, 6, 8, 10, 12, 14, 16, 31]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_sensor_that_is_gone_is_reported_once_started(
    recorder_mock, hass, enable_custom_integrations, spied_sessions, caplog
) -> None:
    hass.set_state(CoreState.starting)
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR}, None)
    assert "not found" not in caplog.text  # it may still be loading
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert f"Plug-in sensor {SENSOR} not found" in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_disabled_sensor_is_reported(
    recorder_mock, hass, enable_custom_integrations, spied_sessions, caplog
) -> None:
    er.async_get(hass).async_get_or_create(
        "binary_sensor",
        "test",
        "cable",
        suggested_object_id="charger_cable",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR}, None)
    assert (
        f"Plug-in sensor {SENSOR} not found or disabled; choose one in the options"
        in caplog.messages
    )
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("registered", [False, True])
async def test_a_sensor_that_is_there_is_not_reported(  # noqa: PLR0917
    recorder_mock, hass, enable_custom_integrations, spied_sessions, caplog, registered
) -> None:
    if registered:  # its own integration hasn't given it a state yet
        er.async_get(hass).async_get_or_create(
            "binary_sensor", "test", "cable", suggested_object_id="charger_cable"
        )
    entry = await _set_up_with(
        hass, {CONF_PLUG_IN_SENSOR: SENSOR}, None if registered else "off"
    )
    assert "Plug-in sensor" not in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("state", [None, "1.2"])
async def test_changes_of_a_measurement_are_ignored(  # noqa: PLR0917
    recorder_mock, hass, enable_custom_integrations, spied_sessions, caplog, state
) -> None:
    # The options couldn't tell: it had no state then, or has gained a unit since
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR}, state)
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        for reading in ("3.4", "5.6", "7.8"):
            hass.states.async_set(SENSOR, reading, {"unit_of_measurement": "kW"})
            await hass.async_block_till_done(wait_background_tasks=True)
    plug_in.assert_not_awaited()
    assert [m for m in caplog.messages if "gives a measurement" in m] == [
        f"Plug-in sensor {SENSOR} gives a measurement or a time, so its changes "
        "are ignored; choose another in the options"
    ]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_unloading_cancels_a_put_off_poll_part_way(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = await _set_up_with(hass, {CONF_PLUG_IN_SENSOR: SENSOR})
    due = entry.runtime_data.ev._last_poll_at + timedelta(minutes=2, seconds=5)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def never_answered(_self) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with patch.object(
        coord_mod.EonNextEVCoordinator, "async_request_refresh", never_answered
    ):
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
        async_fire_time_changed(hass, due)
        await asyncio.wait_for(started.wait(), 5)
        await hass.config_entries.async_unload(entry.entry_id)
        await asyncio.wait_for(cancelled.wait(), 1)


async def test_no_sensor_is_followed_with_polling_turned_off(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = _integration_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={CONF_PLUG_IN_SENSOR: SENSOR}, pref_disable_polling=True
    )
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "binary_sensor", "test", "cable", suggested_object_id="charger_cable"
    )
    hass.states.async_set(SENSOR, "off")
    with patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep):
        assert await _set_up(hass, entry)
    with patch(PLUG_IN, AsyncMock()) as plug_in:
        hass.states.async_set(SENSOR, "on")
        await hass.async_block_till_done()
    plug_in.assert_not_awaited()
    # A rename is still noted, for when polling is turned on again
    renamed = "binary_sensor.driveway_cable"
    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        registry.async_update_entity(SENSOR, new_entity_id=renamed)
        await hass.async_block_till_done()
    assert entry.options[CONF_PLUG_IN_SENSOR] == renamed
    await hass.config_entries.async_unload(entry.entry_id)
