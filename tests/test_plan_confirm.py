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
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import voluptuous as vol
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
    async_capture_events,
    async_fire_time_changed,
)
from test_auth_and_coordinator import _ev, make_coord  # noqa: F401

import custom_components.eon_next_home as integration
from custom_components.eon_next_home.binary_sensor import (
    EonNextSlotActiveBinarySensor,
)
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
from custom_components.eon_next_home.coordinator import _slot_time, describe_plan
from custom_components.eon_next_home.sensor import SENSOR_DESCRIPTIONS

SLEEP = "custom_components.eon_next_home.coordinator.asyncio.sleep"
EARLY = {
    "start": "2099-12-07T01:30:00+00:00",
    "end": "2099-12-07T03:00:00+00:00",
    "type": "SMART",
    "energyAddedKwh": "-10.5",
}
LATE = {
    "start": "2099-12-07T04:00:00+00:00",
    "end": "2099-12-07T05:30:00+00:00",
    "type": "SMART",
    "energyAddedKwh": "-4.25",
}
BOOST = {
    "start": "2099-12-06T18:00:00+00:00",
    "end": "2099-12-06T18:30:00+00:00",
    "type": "BOOST",
    "energyAddedKwh": -3,
}


def _plan(**described):
    """describe_plan's empty answer with these keys filled in."""
    return {"start": None, "end": None, "energy_kwh": 0, "slots": [], **described}


# ── Describing a plan ──────────────────────────────────────────────────────────


def test_describe_plan() -> None:
    assert describe_plan([BOOST, EARLY, LATE]) == {
        "start": "2099-12-06T18:00:00+00:00",
        "end": "2099-12-07T05:30:00+00:00",
        "energy_kwh": 17.75,
        "slots": [
            {
                "start": BOOST["start"],
                "end": BOOST["end"],
                "energy_kwh": 3.0,
                "source": "bump-charge",
            },
            {
                "start": EARLY["start"],
                "end": EARLY["end"],
                "energy_kwh": 10.5,
                "source": "smart-charge",
            },
            {
                "start": LATE["start"],
                "end": LATE["end"],
                "energy_kwh": 4.25,
                "source": "smart-charge",
            },
        ],
    }


def test_describe_an_empty_plan() -> None:
    assert describe_plan([]) == {
        "start": None,
        "end": None,
        "energy_kwh": 0,
        "slots": [],
    }


@pytest.mark.parametrize("energy", [None, "lots", ""])
def test_a_slot_without_a_number_leaves_the_total_unknown(energy) -> None:
    described = describe_plan([EARLY, {**LATE, "energyAddedKwh": energy}])
    assert described["energy_kwh"] is None
    assert [s["energy_kwh"] for s in described["slots"]] == [10.5, None]


def test_slot_kwh_is_rounded_and_totals_are_rounded_again() -> None:
    described = describe_plan(
        [{**EARLY, "energyAddedKwh": "-1.114"}, {**LATE, "energyAddedKwh": "-1.114"}]
    )
    assert [s["energy_kwh"] for s in described["slots"]] == [1.11, 1.11]
    assert described["energy_kwh"] == 2.22


@pytest.mark.parametrize(
    "kind, source",
    [("TEST", "test-charge"), ("NEW_KIND", "new_kind"), (None, None), ("", None)],
)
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


async def test_a_cleared_plan_is_announced_once_the_next_poll_agrees(
    hass, make_coord
) -> None:
    # E.ON clears the old slots before adding new ones, so one empty poll could
    # be E.ON part-way through re-planning
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([]))
    assert events == []
    await _poll(hass, coord, _snapshot([]))
    assert len(events) == 1
    assert events[0].data["start"] is None
    assert events[0].data["slots"] == []
    assert events[0].data["previous_start"] == EARLY["start"]
    # ...and only once
    await _poll(hass, coord, _snapshot([]))
    assert len(events) == 1


async def test_a_plan_caught_part_way_announces_only_the_new_plan(
    hass, make_coord
) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([]))
    await _poll(hass, coord, _snapshot([LATE]))
    assert len(events) == 1
    # Compared with the plan before it was cleared
    assert events[0].data["start"] == LATE["start"]
    assert events[0].data["previous_start"] == EARLY["start"]


async def test_a_plan_cleared_after_a_new_one_also_waits_for_the_next_poll(
    hass, make_coord
) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([LATE]))
    assert len(events) == 1
    await _poll(hass, coord, _snapshot([]))
    assert len(events) == 1
    await _poll(hass, coord, _snapshot([]))
    assert len(events) == 2


async def test_a_plan_cleared_and_put_back_is_not_a_change(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([]))
    await _poll(hass, coord, _snapshot([EARLY]))
    assert events == []
    # The emptied plan was forgotten: a later empty poll waits for the next again
    await _poll(hass, coord, _snapshot([]))
    assert events == []


def _ended(minutes_ago=5):
    """A slot that finished `minutes_ago` minutes before now."""
    end = dt_util.utcnow() - timedelta(minutes=minutes_ago)
    return {
        "start": (end - timedelta(hours=1)).isoformat(),
        "end": end.isoformat(),
        "type": "SMART",
        "energyAddedKwh": "-7",
    }


async def test_a_slot_finishing_is_not_a_new_plan(hass, make_coord) -> None:
    # E.ON drops each slot from its plan once it's over
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    finished = _ended()
    await _poll(hass, coord, _snapshot([finished, LATE]))
    await _poll(hass, coord, _snapshot([LATE]))
    assert events == []


async def test_the_last_slot_finishing_is_not_a_cleared_plan(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([_ended()]))
    await _poll(hass, coord, _snapshot([]))
    await _poll(hass, coord, _snapshot([]))
    assert events == []


async def test_a_new_slot_after_one_finishes_is_a_new_plan(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([_ended(), EARLY]))
    await _poll(hass, coord, _snapshot([EARLY, LATE]))
    assert len(events) == 1


@pytest.mark.parametrize("end", ["2026-13-45T00:30:00+00:00", 1797382740])
async def test_a_slot_end_that_cant_be_read_does_not_stop_the_slot_sensors(
    hass, make_coord, freezer, caplog, end
) -> None:
    """Slot Active still turns off on time, rather than keeping its last state."""
    freezer.move_to("2026-12-16T00:00:00+00:00")
    running = {
        **EARLY,
        "start": "2026-12-15T23:30:00+00:00",
        "end": "2026-12-16T00:30:00+00:00",
    }
    unreadable = {**EARLY, "start": "2026-12-16T03:00:00+00:00", "end": end}
    coord = make_coord()
    coord.device_id = "DEV1"
    coord.update_interval = None
    sensor = EonNextSlotActiveBinarySensor(coord)
    query = AsyncMock(return_value=_snapshot([running]))
    with patch.object(coord, "async_graphql_query", query):
        await coord.async_refresh()
        await MockEntityPlatform(hass).async_add_entities([sensor])
        query.return_value = _snapshot([running, unreadable])
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert coord.last_update_success is True
    assert hass.states.get(sensor.entity_id).state == "on"
    freezer.move_to("2026-12-16T00:30:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "off"
    assert "Unexpected error" not in caplog.text
    await sensor.async_remove()


@pytest.mark.parametrize(
    "value, expected",
    [
        (
            "2026-12-16T00:30:00+00:00",
            datetime(2026, 12, 16, 0, 30, tzinfo=dt_util.UTC),
        ),
        ("2026-12-16T00:30:00", None),  # no offset
        ("2026-13-45T00:30:00+00:00", None),  # an impossible date
        ("soon", None),
        ("", None),
        (1797382740, None),
        (None, None),
    ],
)
def test_slot_time(value, expected) -> None:
    assert _slot_time(value) == expected


@pytest.mark.parametrize(
    "key, field", [("next_dispatch_start", "start"), ("next_dispatch_end", "end")]
)
def test_a_window_time_without_an_offset_is_unknown(key, field) -> None:
    """Home Assistant refuses a time without one, which would stop the sensor."""
    window = next(d for d in SENSOR_DESCRIPTIONS if d.key == key)
    assert window.value_fn({"plannedDispatches": [EARLY]}) == datetime.fromisoformat(
        EARLY[field]
    )
    naive = {**EARLY, field: "2099-12-07T02:00:00"}
    assert window.value_fn({"plannedDispatches": [naive]}) is None
    assert window.value_fn({"plannedDispatches": []}) is None


@pytest.mark.parametrize("end", ["2026-13-45T00:30:00+00:00", 1797382740])
async def test_a_slot_end_that_cant_be_read_does_not_stop_the_poll(
    hass, make_coord, end
) -> None:
    """It's kept as still to come, so the same slot again isn't a new plan."""
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    coord = make_coord()
    unreadable = {**EARLY, "end": end}
    await _poll(hass, coord, _snapshot([unreadable]))
    await _poll(hass, coord, _snapshot([unreadable]))
    assert events == []
    await _poll(hass, coord, _snapshot([unreadable, LATE]))
    assert len(events) == 1


async def test_previous_energy_is_the_latest_seen(hass, make_coord) -> None:
    coord = make_coord()
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    await _poll(hass, coord, _snapshot([EARLY]))
    await _poll(hass, coord, _snapshot([{**EARLY, "energyAddedKwh": "-9.0"}]))
    await _poll(hass, coord, _snapshot([LATE]))
    assert events[0].data["previous_energy_kwh"] == 9.0


@pytest.mark.parametrize(
    "changed",
    [
        {"start": "2099-12-07T01:00:00+00:00"},
        {"end": "2099-12-07T03:30:00+00:00"},
        {"type": "BOOST"},
    ],
)
async def test_any_slot_moving_or_changing_type_is_a_new_plan(
    hass, make_coord, changed
) -> None:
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
    coord.device_id = "DEV2"
    query = AsyncMock(return_value={"flexPlannedDispatches": [EARLY]})
    with patch.object(coord, "async_graphql_query", query):
        assert await coord.async_planned_dispatches("DEV1") == [EARLY]
    # For the car asked about, not necessarily the one linked now
    query.assert_awaited_once_with(QUERY_DISPATCHES, {"deviceId": "DEV1"})


async def test_no_plan_reads_as_empty(make_coord) -> None:
    coord = make_coord()
    coord.device_id = "DEV1"
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={"flexPlannedDispatches": None}),
    ):
        assert await coord.async_planned_dispatches("DEV1") == []


@pytest.mark.parametrize(
    "devices, linked",
    [
        # The car E.ON reports now, not the one from the last poll
        ([{"id": "DEV2", "deviceType": "ELECTRIC_VEHICLES"}], "DEV2"),
        ([{"id": "M1", "deviceType": "ELECTRICITY_METERS"}], None),
        ([], None),
    ],
)
async def test_the_linked_car_is_read_from_eon_now(make_coord, devices, linked) -> None:
    coord = make_coord()
    coord.data = {"devices": [{"id": "DEV1", "deviceType": "ELECTRIC_VEHICLES"}]}
    query = AsyncMock(return_value={"devices": devices})
    with patch.object(coord, "async_graphql_query", query):
        assert await coord.async_linked_vehicle_id() == linked
    query.assert_awaited_once()


async def test_no_car_means_no_plan_and_no_query(make_coord) -> None:
    coord = make_coord()
    with patch.object(coord, "async_graphql_query", AsyncMock()) as query:
        assert await coord.async_planned_dispatches(None) == []
    query.assert_not_awaited()


# ── Waiting for a new plan ─────────────────────────────────────────────────────


async def _wait(coord, before, plans, **kwargs):
    """Wait for a new plan, E.ON answering with each of `plans` in turn."""
    coord.device_id = "DEV1"
    reads = AsyncMock(side_effect=plans)
    with (
        patch.object(coord, "async_planned_dispatches", reads),
        patch(SLEEP, AsyncMock()) as sleep,
    ):
        result = await coord.async_wait_for_new_plan(before, "DEV1", **kwargs)
    assert all(c == call("DEV1") for c in reads.await_args_list)
    return result, reads.await_count, sleep


async def test_a_new_plan_counts_once_two_looks_agree(make_coord) -> None:
    result, reads, sleep = await _wait(
        make_coord(), [EARLY], [[EARLY], [LATE], [LATE], [EARLY]]
    )
    assert result == {"changed": True, "settled": True, **describe_plan([LATE])}
    assert reads == 3
    assert sleep.await_args_list == [call(PLAN_CHECK_SECONDS)] * 3


async def test_a_plan_caught_part_way_is_not_reported(make_coord) -> None:
    # Slots cleared, then the new ones added: the empty plan in between is not the answer
    result, reads, _ = await _wait(make_coord(), [EARLY], [[], [LATE], [LATE]])
    assert result == {"changed": True, "settled": True, **describe_plan([LATE])}
    assert reads == 3


async def test_a_plan_that_goes_back_is_waited_on(make_coord) -> None:
    result, reads, _ = await _wait(
        make_coord(), [EARLY], [[LATE], [EARLY], [EARLY], [BOOST], [BOOST]]
    )
    assert result == {"changed": True, "settled": True, **describe_plan([BOOST])}
    assert reads == 5


async def test_no_new_plan_in_time(make_coord) -> None:
    result, reads, sleep = await _wait(make_coord(), [EARLY], [[EARLY]] * PLAN_CHECKS)
    assert result == {"changed": False, "settled": True, **describe_plan([EARLY])}
    assert reads == PLAN_CHECKS
    assert sleep.await_count == PLAN_CHECKS


async def test_a_new_plan_seen_only_at_the_last_look_still_counts(make_coord) -> None:
    result, reads, _ = await _wait(
        make_coord(), [EARLY], [[EARLY]] * (PLAN_CHECKS - 1) + [[LATE]]
    )
    assert result == {"changed": True, "settled": False, **describe_plan([LATE])}
    assert reads == PLAN_CHECKS


async def test_a_failed_look_is_skipped(make_coord, caplog) -> None:
    caplog.set_level(
        logging.DEBUG, logger="custom_components.eon_next_home.coordinator"
    )
    blip = UpdateFailed("Timed out waiting for E.ON Next")
    result, reads, _ = await _wait(make_coord(), [EARLY], [[LATE], blip, [LATE]])
    assert result == {"changed": True, "settled": True, **describe_plan([LATE])}
    assert reads == 3
    assert (
        "Couldn't check E.ON Next's plan, trying again: Timed out waiting for E.ON Next"
        in caplog.messages
    )


async def test_a_failed_last_look_reports_the_last_plan_read(make_coord) -> None:
    blip = UpdateFailed("Timed out waiting for E.ON Next")
    result, _, _ = await _wait(
        make_coord(), [EARLY], [[EARLY]] * (PLAN_CHECKS - 2) + [[LATE], blip]
    )
    assert result == {"changed": True, "settled": False, **describe_plan([LATE])}


async def test_every_look_failing_is_an_error(make_coord) -> None:
    looks = [
        UpdateFailed(f"E.ON Next API error 50{n}: Oops") for n in range(PLAN_CHECKS)
    ]
    with pytest.raises(
        HomeAssistantError,
        match=rf"^The charging preferences were set, but E.ON Next's plan couldn't be read: E.ON Next API error 50{PLAN_CHECKS - 1}: Oops$",
    ):
        await _wait(make_coord(), [EARLY], looks)


async def test_a_lost_sign_in_is_not_skipped(make_coord) -> None:
    with pytest.raises(ConfigEntryAuthFailed):
        await _wait(
            make_coord(), [EARLY], [ConfigEntryAuthFailed("expired"), [LATE], [LATE]]
        )


async def test_the_wait_is_ten_minutes_checked_every_30_seconds() -> None:
    assert (PLAN_CHECK_SECONDS, PLAN_CHECKS) == (30, 20)


async def test_a_first_plan_from_nothing(make_coord) -> None:
    result, _, _ = await _wait(make_coord(), [], [[EARLY], [EARLY]])
    assert result == {"changed": True, "settled": True, **describe_plan([EARLY])}


async def test_a_slot_finishing_during_the_wait_is_not_a_new_plan(make_coord) -> None:
    finished = _ended()
    result, reads, _ = await _wait(
        make_coord(), [finished, LATE], [[LATE]] * PLAN_CHECKS
    )
    assert result == {"changed": False, "settled": True, **describe_plan([LATE])}
    assert reads == PLAN_CHECKS


async def test_a_new_plan_after_a_slot_finishes_still_counts(make_coord) -> None:
    result, _, _ = await _wait(make_coord(), [_ended(), EARLY], [[LATE], [LATE]])
    assert result == {"changed": True, "settled": True, **describe_plan([LATE])}


async def test_without_the_plan_before_the_first_settled_plan_is_returned(
    make_coord,
) -> None:
    # The plan couldn't be read before the write: nothing to compare with
    result, reads, _ = await _wait(make_coord(), None, [[], [LATE], [LATE], [EARLY]])
    assert result == {"changed": None, "settled": True, **describe_plan([LATE])}
    assert reads == 3


async def test_the_last_polls_plan_decides_when_to_stop_but_isnt_compared(
    make_coord,
) -> None:
    # E.ON hasn't re-planned at the first two looks: they agree, but on the old plan
    result, reads, _ = await _wait(
        make_coord(), [EARLY], [[EARLY], [EARLY], [LATE], [LATE]], compared=False
    )
    assert result == {"changed": None, "settled": True, **describe_plan([LATE])}
    assert reads == 4


async def test_a_plan_caught_mid_clear_isnt_returned_without_a_comparison(
    make_coord,
) -> None:
    result, reads, _ = await _wait(
        make_coord(), [EARLY], [[], [LATE], [LATE]], compared=False
    )
    assert result == {"changed": None, "settled": True, **describe_plan([LATE])}
    assert reads == 3


async def test_no_re_plan_in_time_without_a_comparison(make_coord) -> None:
    result, reads, _ = await _wait(
        make_coord(), [EARLY], [[EARLY]] * PLAN_CHECKS, compared=False
    )
    assert result == {"changed": None, "settled": True, **describe_plan([EARLY])}
    assert reads == PLAN_CHECKS


async def test_without_the_plan_before_an_unchanged_plan_is_returned(
    make_coord,
) -> None:
    result, reads, _ = await _wait(make_coord(), None, [[EARLY], [EARLY]])
    assert result == {"changed": None, "settled": True, **describe_plan([EARLY])}
    assert reads == 2


@pytest.mark.parametrize("new_car", ["DEV2", None])
@pytest.mark.parametrize("look", [[LATE], UpdateFailed("Timed out")])
async def test_another_car_while_waiting_is_an_error(make_coord, new_car, look) -> None:
    coord = make_coord()
    coord.device_id = "DEV1"
    looks = iter([[EARLY], look])

    async def read(device_id):
        answer = next(looks)
        if answer is look:
            # A poll during this check followed E.ON to another car (or to none)
            coord.device_id = new_car
            if isinstance(look, Exception):
                raise look
        return answer

    reads = AsyncMock(side_effect=read)
    with (
        patch.object(coord, "async_planned_dispatches", reads),
        patch(SLEEP, AsyncMock()),
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"^The charging preferences were set, but E\.ON Next switched to another car while waiting for its plan$",
        ):
            await coord.async_wait_for_new_plan([EARLY], "DEV1")
    # It still asked about the car the preferences were set for
    assert reads.await_args_list == [call("DEV1"), call("DEV1")]


# ── Quick polling after a write ────────────────────────────────────────────────


LINKED = {"devices": [{"id": "DEV1", "deviceType": "ELECTRIC_VEHICLES"}]}


async def test_a_write_starts_quick_polling(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 15, CONF_ADAPTIVE_POLLING: True})
    now = datetime(2026, 12, 6, 19, 0, tzinfo=dt_util.UTC)
    with (
        patch.object(coord, "_async_read_preferences", AsyncMock(return_value=LINKED)),
        patch.object(coord, "async_set_preferences", AsyncMock()),
        patch.object(coord, "_async_confirm_preferences", AsyncMock(return_value={})),
        patch("homeassistant.util.dt.utcnow", return_value=now),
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
    with (
        patch.object(coord, "_async_read_preferences", AsyncMock(return_value=LINKED)),
        patch.object(
            coord,
            "async_set_preferences",
            AsyncMock(side_effect=RuntimeError("refused")),
        ),
        pytest.raises(RuntimeError),
    ):
        await coord.async_set_charge_preferences(target_soc=80)
    assert coord._busy_until is None


# ── wait_for_plan on the actions ───────────────────────────────────────────────

HELD = {
    "target_charge": 80,
    "ready_by": "07:00",
    "same_every_day": True,
    "vehicle_id": "DEV2",
}
NEW = {"changed": True, **describe_plan([LATE])}


@pytest.fixture
async def actions(hass):
    assert await integration.async_setup(hass, {})
    # The last poll saw DEV1; E.ON reports DEV2 as linked now
    coordinator = SimpleNamespace(
        device_id="DEV1",
        async_linked_vehicle_id=AsyncMock(return_value="DEV2"),
        async_set_charge_preferences=AsyncMock(return_value=HELD),
        async_replan=AsyncMock(return_value=HELD),
        async_request_refresh=AsyncMock(),
        async_planned_dispatches=AsyncMock(return_value=[EARLY]),
        polled_plan=MagicMock(return_value=[BOOST]),
        async_wait_for_new_plan=AsyncMock(return_value=NEW),
    )
    calls = []

    def recording(name, mock):
        def record(*args, **kwargs):
            calls.append(name)
            return mock.return_value

        return record

    for name in (
        "async_linked_vehicle_id",
        "async_set_charge_preferences",
        "async_replan",
        "async_request_refresh",
        "async_planned_dispatches",
        "async_wait_for_new_plan",
    ):
        mock = getattr(coordinator, name)
        mock.side_effect = recording(name, mock)
    entry = MockConfigEntry(domain=DOMAIN, entry_id="E1")
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(ev=coordinator)
    return coordinator, calls


async def test_set_charge_preferences_can_wait_for_the_plan(hass, actions) -> None:
    coordinator, calls = actions
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        {"target_charge": 80, "wait_for_plan": True},
        blocking=True,
        return_response=True,
    )
    assert response == {**HELD, "plan": NEW}
    # The plan is read before the write, so a change E.ON makes at once still counts
    assert calls == [
        "async_linked_vehicle_id",
        "async_planned_dispatches",
        "async_set_charge_preferences",
        "async_request_refresh",
        "async_wait_for_new_plan",
        "async_request_refresh",
    ]
    # The plan and the write are both for the car linked now, not the last poll's
    coordinator.async_planned_dispatches.assert_awaited_once_with("DEV2")
    coordinator.async_wait_for_new_plan.assert_awaited_once_with(
        [EARLY], "DEV2", compared=True
    )
    coordinator.polled_plan.assert_not_called()
    coordinator.async_set_charge_preferences.assert_awaited_once_with(
        target_soc=80, ready_by=None, expected_vehicle_id="DEV2"
    )


async def test_replan_can_wait_for_the_plan(hass, actions) -> None:
    coordinator, calls = actions
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_REPLAN,
        {"wait_for_plan": True},
        blocking=True,
        return_response=True,
    )
    assert response == {**HELD, "plan": NEW}
    assert calls == [
        "async_linked_vehicle_id",
        "async_planned_dispatches",
        "async_replan",
        "async_wait_for_new_plan",
        "async_request_refresh",
    ]
    coordinator.async_replan.assert_awaited_once_with("DEV2")
    coordinator.async_wait_for_new_plan.assert_awaited_once_with(
        [EARLY], "DEV2", compared=True
    )


async def test_a_given_vehicle_is_the_one_waited_for(hass, actions) -> None:
    coordinator, _ = actions
    # The guarded write only succeeds on that car, so that's the one read back
    coordinator.async_replan.return_value = {**HELD, "vehicle_id": "car"}
    await hass.services.async_call(
        DOMAIN,
        SERVICE_REPLAN,
        {"wait_for_plan": True, "expected_vehicle_id": "car"},
        blocking=True,
    )
    coordinator.async_linked_vehicle_id.assert_not_awaited()
    coordinator.async_planned_dispatches.assert_awaited_once_with("car")
    coordinator.async_replan.assert_awaited_once_with("car")
    coordinator.async_wait_for_new_plan.assert_awaited_once_with(
        [EARLY], "car", compared=True
    )


@pytest.mark.parametrize("data", [{}, {"wait_for_plan": False}])
@pytest.mark.parametrize(
    "service, extra",
    [(SERVICE_SET_CHARGE_PREFERENCES, {"ready_by": "07:00"}), (SERVICE_REPLAN, {})],
)
async def test_without_wait_for_plan_nothing_waits(
    hass, actions, data, service, extra
) -> None:
    coordinator, _ = actions
    response = await hass.services.async_call(
        DOMAIN, service, {**extra, **data}, blocking=True, return_response=True
    )
    assert response == HELD
    coordinator.async_planned_dispatches.assert_not_awaited()
    coordinator.async_wait_for_new_plan.assert_not_awaited()


@pytest.mark.parametrize(
    "service, extra",
    [(SERVICE_SET_CHARGE_PREFERENCES, {"ready_by": "07:00"}), (SERVICE_REPLAN, {})],
)
async def test_wait_for_plan_must_be_yes_or_no(hass, actions, service, extra) -> None:
    coordinator, _ = actions
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, service, {**extra, "wait_for_plan": "maybe"}, blocking=True
        )
    coordinator.async_planned_dispatches.assert_not_awaited()


async def test_wait_for_plan_alone_is_not_enough_to_set(hass, actions) -> None:
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_CHARGE_PREFERENCES,
            {"wait_for_plan": True},
            blocking=True,
        )


async def test_a_failed_write_does_not_wait(hass, actions) -> None:
    coordinator, _ = actions
    coordinator.async_replan.side_effect = HomeAssistantError("no preferences")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, SERVICE_REPLAN, {"wait_for_plan": True}, blocking=True
        )
    coordinator.async_wait_for_new_plan.assert_not_awaited()


@pytest.mark.parametrize(
    "service, extra",
    [(SERVICE_SET_CHARGE_PREFERENCES, {"ready_by": "07:00"}), (SERVICE_REPLAN, {})],
)
async def test_the_write_is_made_when_the_plan_before_cant_be_read(
    hass, actions, service, extra, caplog
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.eon_next_home")
    coordinator, _ = actions
    coordinator.async_planned_dispatches.side_effect = UpdateFailed("Too many requests")
    unknown = {"changed": None, **describe_plan([LATE])}
    coordinator.async_wait_for_new_plan.side_effect = None
    coordinator.async_wait_for_new_plan.return_value = unknown
    response = await hass.services.async_call(
        DOMAIN,
        service,
        {**extra, "wait_for_plan": True},
        blocking=True,
        return_response=True,
    )
    # As it would be without wait_for_plan, with the plan uncompared
    assert response == {**HELD, "plan": unknown}
    # The last poll's plan decides when to stop, but isn't compared with
    coordinator.polled_plan.assert_called_once_with("DEV2")
    coordinator.async_wait_for_new_plan.assert_awaited_once_with(
        [BOOST], "DEV2", compared=False
    )
    assert "Couldn't read E.ON Next's plan before the change: Too many requests" in (
        caplog.messages
    )


async def test_the_write_is_made_when_the_linked_car_cant_be_read(
    hass, actions
) -> None:
    coordinator, _ = actions
    coordinator.async_linked_vehicle_id.side_effect = UpdateFailed("Too many requests")
    coordinator.async_wait_for_new_plan.side_effect = None
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        {"ready_by": "07:00", "wait_for_plan": True},
        blocking=True,
    )
    # Unpinned: the write still checks the linked car itself, just before writing
    coordinator.async_set_charge_preferences.assert_awaited_once_with(
        target_soc=None, ready_by="07:00", expected_vehicle_id=None
    )
    coordinator.async_planned_dispatches.assert_not_awaited()
    coordinator.polled_plan.assert_called_once_with("DEV1")
    # The write went to DEV2 (read back from E.ON), not the last poll's DEV1, so
    # it's DEV2's plan that's waited for, and DEV1's polled plan can't stand in
    coordinator.async_wait_for_new_plan.assert_awaited_once_with(
        None, "DEV2", compared=False
    )


async def test_the_polled_plan_stands_in_when_the_write_went_to_that_car(
    hass, actions
) -> None:
    coordinator, _ = actions
    coordinator.async_linked_vehicle_id.side_effect = UpdateFailed("Too many requests")
    coordinator.async_set_charge_preferences.return_value = {
        **HELD,
        "vehicle_id": "DEV1",
    }
    coordinator.async_wait_for_new_plan.side_effect = None
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        {"ready_by": "07:00", "wait_for_plan": True},
        blocking=True,
    )
    coordinator.async_wait_for_new_plan.assert_awaited_once_with(
        [BOOST], "DEV1", compared=False
    )


@pytest.mark.parametrize(
    "error", [ConfigEntryAuthFailed("expired"), HomeAssistantError("other")]
)
async def test_only_a_failed_read_is_ridden_out_before_the_write(
    hass, actions, error
) -> None:
    coordinator, _ = actions
    coordinator.async_planned_dispatches.side_effect = error
    with pytest.raises(type(error)):
        await hass.services.async_call(
            DOMAIN, SERVICE_REPLAN, {"wait_for_plan": True}, blocking=True
        )
    coordinator.async_replan.assert_not_awaited()


# ── Which slots are still to come ──────────────────────────────────────────────

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=dt_util.UTC)


@pytest.mark.parametrize(
    "end, live",
    [
        ("2026-12-07T11:59:59+00:00", False),
        # A slot ending now has finished
        ("2026-12-07T12:00:00+00:00", False),
        ("2026-12-07T13:00:00+01:00", False),
        ("2026-12-07T12:00:01+00:00", True),
        ("2026-12-07T13:00:01+01:00", True),
        # Can't tell it has finished: kept
        (None, True),
        ("", True),
        ("soon", True),
        ("2026-12-07T11:00:00", True),
    ],
)
def test_live_slots(end, live) -> None:
    from custom_components.eon_next_home.coordinator import _live, _live_key

    slot = {"start": "2026-12-07T10:00:00+00:00", "end": end, "type": "SMART"}
    assert _live([slot, LATE], NOW) == ([slot, LATE] if live else [LATE])
    assert _live_key([slot], NOW) == (
        (("2026-12-07T10:00:00+00:00", end, "SMART"),) if live else ()
    )


# ── The plan as of the last poll ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("data", "device_id", "expected"),
    [
        (_snapshot([EARLY]), "DEV1", [EARLY]),
        (_snapshot([]), "DEV1", []),
        ({"devices": [_ev("DEV1")]}, "DEV1", []),
        ({"devices": [_ev("DEV1")], "flexPlannedDispatches": None}, "DEV1", []),
        # The last poll was for another car, or there wasn't one
        (_snapshot([EARLY], dev_id="DEV2"), "DEV1", None),
        (None, "DEV1", None),
        ({}, "DEV1", None),
        # No car to ask about
        (_snapshot([EARLY]), None, None),
    ],
)
async def test_polled_plan(make_coord, data, device_id, expected) -> None:
    coord = make_coord()
    coord.data = data
    assert coord.polled_plan(device_id) == expected
