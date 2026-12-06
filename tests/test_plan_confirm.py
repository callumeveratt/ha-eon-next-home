"""Tests for confirming E.ON's plan after a change.

Three parts: a plan_changed event whenever a poll finds E.ON's planned slots
have changed; quick polling (with adaptive polling on) straight after a
preference write; and wait_for_plan on both actions, which waits for E.ON's
new plan and returns it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest
import voluptuous as vol
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events
from test_auth_and_coordinator import _ev, make_coord  # noqa: F401

import custom_components.eon_next_home as integration
from custom_components.eon_next_home.const import (
    CONF_ADAPTIVE_POLLING,
    CONF_SCAN_INTERVAL,
    DOMAIN,
    EVENT_PLAN_CHANGED,
    PLAN_CHECK_SECONDS,
    PLAN_CHECKS,
    QUERY_DISPATCHES,
    SERVICE_REPLAN,
    SERVICE_SET_CHARGE_PREFERENCES,
)
from custom_components.eon_next_home.coordinator import describe_plan

SLEEP = "custom_components.eon_next_home.coordinator.asyncio.sleep"
EARLY = {"start": "2026-12-07T01:30:00+00:00", "end": "2026-12-07T03:00:00+00:00", "type": "SMART", "energyAddedKwh": "-10.5"}
LATE = {"start": "2026-12-07T04:00:00+00:00", "end": "2026-12-07T05:30:00+00:00", "type": "SMART", "energyAddedKwh": "-4.25"}
BOOST = {"start": "2026-12-06T18:00:00+00:00", "end": "2026-12-06T18:30:00+00:00", "type": "BOOST", "energyAddedKwh": -3}


def _plan(**described):
    """describe_plan's empty answer with these keys filled in."""
    return {"start": None, "end": None, "energy_kwh": 0, "slots": [], **described}


# ── Describing a plan ──────────────────────────────────────────────────────────


def test_describe_plan() -> None:
    assert describe_plan([BOOST, EARLY, LATE]) == {
        "start": "2026-12-06T18:00:00+00:00",
        "end": "2026-12-07T05:30:00+00:00",
        "energy_kwh": 17.75,
        "slots": [
            {"start": BOOST["start"], "end": BOOST["end"], "energy_kwh": 3.0, "source": "bump-charge"},
            {"start": EARLY["start"], "end": EARLY["end"], "energy_kwh": 10.5, "source": "smart-charge"},
            {"start": LATE["start"], "end": LATE["end"], "energy_kwh": 4.25, "source": "smart-charge"},
        ],
    }


def test_describe_an_empty_plan() -> None:
    assert describe_plan([]) == {"start": None, "end": None, "energy_kwh": 0, "slots": []}


@pytest.mark.parametrize("energy", [None, "lots", ""])
def test_a_slot_without_a_number_leaves_the_total_unknown(energy) -> None:
    described = describe_plan([EARLY, {**LATE, "energyAddedKwh": energy}])
    assert described["energy_kwh"] is None
    assert [s["energy_kwh"] for s in described["slots"]] == [10.5, None]


def test_slot_kwh_is_rounded_and_totals_are_rounded_again() -> None:
    described = describe_plan([{**EARLY, "energyAddedKwh": "-1.114"}, {**LATE, "energyAddedKwh": "-1.114"}])
    assert [s["energy_kwh"] for s in described["slots"]] == [1.11, 1.11]
    assert described["energy_kwh"] == 2.22


@pytest.mark.parametrize("kind, source", [("TEST", "test-charge"), ("NEW_KIND", "new_kind"), (None, None), ("", None)])
def test_slot_sources(kind, source) -> None:
    assert describe_plan([{**EARLY, "type": kind}])["slots"][0]["source"] == source


# ── The plan_changed event ─────────────────────────────────────────────────────


def _snapshot(slots=(), dev_id="DEV1"):
    return {"devices": [_ev(dev_id)], "flexPlannedDispatches": list(slots)}


async def _poll(hass, coord, snapshot):
    """One poll returning this snapshot; keeps it as the coordinator's data."""
    coord.device_id = _ev_id = snapshot["devices"][0]["id"]
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=snapshot)):
        coord.data = await coord._async_update_data()
    await hass.async_block_till_done()
    assert coord.device_id == _ev_id


async def test_a_new_plan_is_announced(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    # The first poll has nothing to compare with
    assert events == []
    await _poll(hass, coord, _snapshot([EARLY, LATE]))
    assert [e.data for e in events] == [
        {
            "config_entry_id": coord._entry.entry_id,
            "device_id": "DEV1",
            "vehicle": "My EV",
            **describe_plan([EARLY, LATE]),
            "previous_start": EARLY["start"],
            "previous_end": EARLY["end"],
            "previous_energy_kwh": 10.5,
            "previous_slots": describe_plan([EARLY])["slots"],
        }
    ]


async def test_a_cleared_plan_is_announced(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([]))
    assert len(events) == 1
    assert events[0].data["start"] is None
    assert events[0].data["slots"] == []
    assert events[0].data["previous_start"] == EARLY["start"]


@pytest.mark.parametrize(
    "changed",
    [
        {"start": "2026-12-07T01:00:00+00:00"},
        {"end": "2026-12-07T03:30:00+00:00"},
        {"type": "BOOST"},
    ],
)
async def test_any_slot_moving_or_changing_type_is_a_new_plan(hass, make_coord, changed) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([{**EARLY, **changed}]))
    assert len(events) == 1


async def test_only_the_energy_changing_is_not_a_new_plan(hass, make_coord) -> None:
    # E.ON recalculates the kWh as the car's charge updates
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([{**EARLY, "energyAddedKwh": "-9.0"}]))
    await _poll(hass, coord, _snapshot([{**EARLY, "energyAddedKwh": "-9.0"}]))
    assert events == []


async def test_another_car_is_not_a_new_plan(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([LATE], dev_id="DEV2"))
    assert events == []
    # ...but the next change to that car's plan is
    await _poll(hass, coord, _snapshot([EARLY], dev_id="DEV2"))
    assert len(events) == 1
    assert events[0].data["device_id"] == "DEV2"


# ── Reading the plan now ───────────────────────────────────────────────────────


async def test_planned_dispatches_are_read_from_eon_now(make_coord) -> None:
    coord = make_coord()
    coord.device_id = "DEV1"
    query = AsyncMock(return_value={"flexPlannedDispatches": [EARLY]})
    with patch.object(coord, "async_graphql_query", query):
        assert await coord.async_planned_dispatches() == [EARLY]
    query.assert_awaited_once_with(QUERY_DISPATCHES, {"deviceId": "DEV1"})


async def test_no_plan_reads_as_empty(make_coord) -> None:
    coord = make_coord()
    coord.device_id = "DEV1"
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value={"flexPlannedDispatches": None})):
        assert await coord.async_planned_dispatches() == []


async def test_no_car_means_no_plan_and_no_query(make_coord) -> None:
    coord = make_coord()
    coord.device_id = None
    with patch.object(coord, "async_graphql_query", AsyncMock()) as query:
        assert await coord.async_planned_dispatches() == []
    query.assert_not_awaited()


# ── Waiting for a new plan ─────────────────────────────────────────────────────


async def _wait(coord, before, plans):
    """Wait for a new plan, E.ON answering with each of `plans` in turn."""
    reads = AsyncMock(side_effect=plans)
    with patch.object(coord, "async_planned_dispatches", reads), patch(SLEEP, AsyncMock()) as sleep:
        result = await coord.async_wait_for_new_plan(before)
    return result, reads.await_count, sleep


async def test_a_new_plan_counts_once_two_looks_agree(make_coord) -> None:
    result, reads, sleep = await _wait(make_coord(), [EARLY], [[EARLY], [LATE], [LATE], [EARLY]])
    assert result == {"changed": True, **describe_plan([LATE])}
    assert reads == 3
    assert sleep.await_args_list == [call(PLAN_CHECK_SECONDS)] * 3


async def test_a_plan_caught_part_way_is_not_reported(make_coord) -> None:
    # Slots cleared, then the new ones added: the empty plan in between is not the answer
    result, reads, _ = await _wait(make_coord(), [EARLY], [[], [LATE], [LATE]])
    assert result == {"changed": True, **describe_plan([LATE])}
    assert reads == 3


async def test_a_plan_that_goes_back_is_waited_on(make_coord) -> None:
    result, reads, _ = await _wait(make_coord(), [EARLY], [[LATE], [EARLY], [EARLY], [BOOST], [BOOST]])
    assert result == {"changed": True, **describe_plan([BOOST])}
    assert reads == 5


async def test_no_new_plan_in_time(make_coord) -> None:
    result, reads, sleep = await _wait(make_coord(), [EARLY], [[EARLY]] * PLAN_CHECKS)
    assert result == {"changed": False, **describe_plan([EARLY])}
    assert reads == PLAN_CHECKS
    assert sleep.await_count == PLAN_CHECKS


async def test_a_new_plan_seen_only_at_the_last_look_still_counts(make_coord) -> None:
    result, reads, _ = await _wait(make_coord(), [EARLY], [[EARLY]] * (PLAN_CHECKS - 1) + [[LATE]])
    assert result == {"changed": True, **describe_plan([LATE])}
    assert reads == PLAN_CHECKS


async def test_a_failed_look_is_skipped(make_coord, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.eon_next_home.coordinator")
    blip = UpdateFailed("Timed out waiting for E.ON Next")
    result, reads, _ = await _wait(make_coord(), [EARLY], [[LATE], blip, [LATE]])
    assert result == {"changed": True, **describe_plan([LATE])}
    assert reads == 3
    assert "Couldn't check E.ON Next's plan, trying again: Timed out waiting for E.ON Next" in caplog.messages


async def test_a_failed_last_look_reports_the_last_plan_read(make_coord) -> None:
    blip = UpdateFailed("Timed out waiting for E.ON Next")
    result, _, _ = await _wait(make_coord(), [EARLY], [[EARLY]] * (PLAN_CHECKS - 2) + [[LATE], blip])
    assert result == {"changed": True, **describe_plan([LATE])}


async def test_every_look_failing_is_an_error(make_coord) -> None:
    looks = [UpdateFailed(f"E.ON Next API error 50{n}: Oops") for n in range(PLAN_CHECKS)]
    with pytest.raises(
        HomeAssistantError,
        match=rf"^The charging preferences were set, but E.ON Next's plan couldn't be read: E.ON Next API error 50{PLAN_CHECKS - 1}: Oops$",
    ):
        await _wait(make_coord(), [EARLY], looks)


async def test_a_lost_sign_in_is_not_skipped(make_coord) -> None:
    with pytest.raises(ConfigEntryAuthFailed):
        await _wait(make_coord(), [EARLY], [ConfigEntryAuthFailed("expired"), [LATE], [LATE]])


async def test_the_wait_is_ten_minutes_checked_every_30_seconds() -> None:
    assert (PLAN_CHECK_SECONDS, PLAN_CHECKS) == (30, 20)


async def test_a_first_plan_from_nothing(make_coord) -> None:
    result, _, _ = await _wait(make_coord(), [], [[EARLY], [EARLY]])
    assert result == {"changed": True, **describe_plan([EARLY])}


# ── Quick polling after a write ────────────────────────────────────────────────


async def test_a_write_starts_quick_polling(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    now = datetime(2026, 12, 6, 19, 0, tzinfo=dt_util.UTC)
    with patch.object(coord, "_async_read_preferences", AsyncMock(return_value={})), patch.object(
        coord, "async_set_preferences", AsyncMock()
    ), patch.object(coord, "_async_confirm_preferences", AsyncMock(return_value={})), patch(
        "homeassistant.util.dt.utcnow", return_value=now
    ):
        await coord.async_set_charge_preferences(target_soc=80)
    assert coord.update_interval == timedelta(minutes=2)
    assert coord._busy_until == now + timedelta(minutes=15)


async def test_quick_polling_never_slows_a_faster_scan_interval(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 1, CONF_ADAPTIVE_POLLING: True})
    coord._start_busy()
    assert coord.update_interval == timedelta(minutes=1)


async def test_no_quick_polling_without_adaptive_polling(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15})
    coord._start_busy()
    assert coord.update_interval == timedelta(minutes=15)
    assert coord._busy_until is None


async def test_a_failed_write_does_not_start_quick_polling(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    with patch.object(coord, "_async_read_preferences", AsyncMock(return_value={})), patch.object(
        coord, "async_set_preferences", AsyncMock(side_effect=RuntimeError("refused"))
    ), pytest.raises(RuntimeError):
        await coord.async_set_charge_preferences(target_soc=80)
    assert coord._busy_until is None


# ── wait_for_plan on the actions ───────────────────────────────────────────────

HELD = {"target_charge": 80, "ready_by": "07:00", "same_every_day": True}
NEW = {"changed": True, **describe_plan([LATE])}


@pytest.fixture
async def actions(hass):
    assert await integration.async_setup(hass, {})
    coordinator = SimpleNamespace(
        async_set_charge_preferences=AsyncMock(return_value=HELD),
        async_replan=AsyncMock(return_value=HELD),
        async_request_refresh=AsyncMock(),
        async_planned_dispatches=AsyncMock(return_value=[EARLY]),
        async_wait_for_new_plan=AsyncMock(return_value=NEW),
    )
    calls = []

    def recording(name, mock):
        def record(*args, **kwargs):
            calls.append(name)
            return mock.return_value

        return record

    for name in ("async_set_charge_preferences", "async_replan", "async_request_refresh", "async_planned_dispatches", "async_wait_for_new_plan"):
        mock = getattr(coordinator, name)
        mock.side_effect = recording(name, mock)
    hass.data.setdefault(DOMAIN, {})["E1"] = SimpleNamespace(ev=coordinator)
    yield coordinator, calls
    hass.data.pop(DOMAIN, None)


async def test_set_charge_preferences_can_wait_for_the_plan(hass, actions) -> None:
    coordinator, calls = actions
    response = await hass.services.async_call(
        DOMAIN, SERVICE_SET_CHARGE_PREFERENCES, {"target_charge": 80, "wait_for_plan": True}, blocking=True, return_response=True
    )
    assert response == {**HELD, "plan": NEW}
    # The plan is read before the write, so a change E.ON makes at once still counts
    assert calls == [
        "async_planned_dispatches",
        "async_set_charge_preferences",
        "async_request_refresh",
        "async_wait_for_new_plan",
        "async_request_refresh",
    ]
    coordinator.async_wait_for_new_plan.assert_awaited_once_with([EARLY])
    coordinator.async_set_charge_preferences.assert_awaited_once_with(target_soc=80, ready_by=None)


async def test_replan_can_wait_for_the_plan(hass, actions) -> None:
    coordinator, calls = actions
    response = await hass.services.async_call(
        DOMAIN, SERVICE_REPLAN, {"wait_for_plan": True}, blocking=True, return_response=True
    )
    assert response == {**HELD, "plan": NEW}
    assert calls == ["async_planned_dispatches", "async_replan", "async_wait_for_new_plan", "async_request_refresh"]
    coordinator.async_wait_for_new_plan.assert_awaited_once_with([EARLY])


@pytest.mark.parametrize("data", [{}, {"wait_for_plan": False}])
@pytest.mark.parametrize("service, extra", [(SERVICE_SET_CHARGE_PREFERENCES, {"ready_by": "07:00"}), (SERVICE_REPLAN, {})])
async def test_without_wait_for_plan_nothing_waits(hass, actions, data, service, extra) -> None:
    coordinator, _ = actions
    response = await hass.services.async_call(DOMAIN, service, {**extra, **data}, blocking=True, return_response=True)
    assert response == HELD
    coordinator.async_planned_dispatches.assert_not_awaited()
    coordinator.async_wait_for_new_plan.assert_not_awaited()


@pytest.mark.parametrize("service, extra", [(SERVICE_SET_CHARGE_PREFERENCES, {"ready_by": "07:00"}), (SERVICE_REPLAN, {})])
async def test_wait_for_plan_must_be_yes_or_no(hass, actions, service, extra) -> None:
    coordinator, _ = actions
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, service, {**extra, "wait_for_plan": "maybe"}, blocking=True)
    coordinator.async_planned_dispatches.assert_not_awaited()


async def test_wait_for_plan_alone_is_not_enough_to_set(hass, actions) -> None:
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, SERVICE_SET_CHARGE_PREFERENCES, {"wait_for_plan": True}, blocking=True)


async def test_a_failed_write_does_not_wait(hass, actions) -> None:
    coordinator, _ = actions
    coordinator.async_replan.side_effect = HomeAssistantError("no preferences")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, SERVICE_REPLAN, {"wait_for_plan": True}, blocking=True)
    coordinator.async_wait_for_new_plan.assert_not_awaited()
