"""Tests for following the car E.ON is smart charging, with several on an account.

E.ON can keep more than one car registered for smart charging on an account, and
lists them in a fixed order. The original EV entities and the actions follow the
one it's charging.
"""

from __future__ import annotations

from datetime import time as dt_time
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import async_capture_events
from test_auth_and_coordinator import (  # noqa: F401
    ACCOUNT,
    BASE_DATA,
    DISPATCHES,
    _ev,
    make_coord,
)
from test_preferences import _held, _week

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import (
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    DOMAIN,
    EVENT_PLAN_CHANGED,
    PAUSE_CONFIRM_SECONDS,
    QUERY_DEVICE_PREFERENCES,
    QUERY_DISPATCHES,
)
from custom_components.eon_next_home.history import EonNextChargingHistoryCoordinator
from custom_components.eon_next_home.number import EonNextEVSocNumber
from custom_components.eon_next_home.switch import (
    EonNextEVBoostChargeSwitch,
    EonNextEVSmartControlSwitch,
)
from custom_components.eon_next_home.time import EonNextEVReadyByTime

MANAGED, READY, AWAY = (
    "SMART_CONTROL_IN_PROGRESS",
    "SMART_CONTROL_CAPABLE",
    "SMART_CONTROL_NOT_AVAILABLE",
)


def _car(dev_id, name, state=READY, soc=100):
    return {
        **_ev(dev_id),
        "name": name,
        "status": {"currentState": state, "isSuspended": False},
        "preferences": _held(_week(soc=soc), dev_id)["devices"][0]["preferences"],
    }


def _tesla(state=READY, soc=100):
    return _car("T-3df0", "Tesla Model 3", state, soc)


def _skoda(state=READY, soc=100):
    return _car("S-409a", "Skoda Enyaq", state, soc)


def _on(make_coord, car, *cars):
    """A coordinator following car, with these cars as last polled."""
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40, CONF_DEVICE_ID: car})
    if cars:
        coord.data = coord_mod._with_legacy_keys({"devices": list(cars)})
    return coord


def _answers(coord, *answers):
    return patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answers))


def _sending(coord):
    return patch.object(coord, "async_graphql_mutation", AsyncMock())


TESLA, SKODA = _tesla(), _skoda()


# ── Which car to follow ─────────────────────────────────────────────────────

NAMELESS = {**_car(None, "Unknown", MANAGED), "id": None}


@pytest.mark.parametrize(
    "tesla, skoda, others, expected",
    [
        # E.ON is charging one of them. The Tesla is shown, and listed first
        (READY, MANAGED, [], "S-409a"),
        (AWAY, "BOOSTING", [], "S-409a"),
        (MANAGED, READY, [], "T-3df0"),
        # Both at once: no telling which, so stay
        (MANAGED, "BOOSTING", [], "T-3df0"),
        # Neither, and the Tesla has gone: the Skoda if it's plugged in
        (AWAY, READY, [], "S-409a"),
        (AWAY, AWAY, [], "T-3df0"),
        (AWAY, "LOST_CONNECTION", [], "T-3df0"),
        # Neither, and the Tesla is there, or doesn't say it's away: stay
        (READY, READY, [], "T-3df0"),
        # A broken link stays on screen, so its sensor stays on
        ("LOST_CONNECTION", READY, [], "T-3df0"),
        ("AUTHENTICATION_FAILED", READY, [], "T-3df0"),
        # Neither, and the Tesla is suspended: the ready one
        ("SMART_CONTROL_OFF", READY, [], "S-409a"),
        ("SMART_CONTROL_OFF", AWAY, [], "T-3df0"),
        (None, READY, [], "T-3df0"),
        # Two others are ready: no telling which
        (AWAY, READY, [_car("K-0001", "Kia")], "T-3df0"),
        # The one E.ON is charging comes before one that's only ready
        (AWAY, READY, [_car("K-0001", "Kia", MANAGED)], "K-0001"),
        (
            AWAY,
            READY,
            [_car("K-0001", "Kia", MANAGED), _car("V-0002", "Volvo", MANAGED)],
            "T-3df0",
        ),
        # A car without an ID, and a charger, don't count
        (READY, READY, [NAMELESS], "T-3df0"),
        (
            READY,
            READY,
            [{"id": "CP1", "deviceType": "CP", "status": {"currentState": MANAGED}}],
            "T-3df0",
        ),
    ],
)
def test_car_to_follow(tesla, skoda, others, expected) -> None:
    data = {"devices": [_tesla(tesla), _skoda(skoda), *others]}
    assert coord_mod._car_to_follow(data, "T-3df0") == expected


@pytest.mark.parametrize("shown", [None, "GONE"])
def test_without_the_car_shown_its_e_ons_first(shown) -> None:
    data = {"devices": [NAMELESS, _skoda(), {**_tesla(), "status": None}]}
    assert coord_mod._car_to_follow(data, shown) == "S-409a"
    # Unless that one is away and another is ready, as it would be next time
    data = {"devices": [_skoda(AWAY), _tesla()]}
    assert coord_mod._car_to_follow(data, shown) == "T-3df0"


@pytest.mark.parametrize("data", [{}, {"devices": None}, {"devices": []}])
def test_no_car_to_follow(data) -> None:
    assert coord_mod._car_to_follow(data, "T-3df0") is None


# ── Polls ───────────────────────────────────────────────────────────────────


async def test_a_poll_follows_the_car_e_on_is_charging(make_coord) -> None:
    # The combined request asks for the Tesla's plan; E.ON is on the Skoda
    coord = _on(make_coord, "T-3df0")
    plans = {"T-3df0": DISPATCHES[1:], "S-409a": DISPATCHES[:1]}

    async def answer(query, variables):
        plan = {"flexPlannedDispatches": plans[variables["deviceId"]]}
        if query == QUERY_DISPATCHES:
            return plan
        return {"devices": [_tesla(), _skoda(MANAGED)], **plan}

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        out = await coord._async_update_data()
    assert [d["id"] for d in out["devices"]] == ["S-409a", "T-3df0"]
    assert out["flexPlannedDispatches"] == DISPATCHES[:1]
    assert {c["id"]: c["plan"] for c in out["ev_fleet"]} == plans
    assert coord.device_id == coord._entry.data[CONF_DEVICE_ID] == "S-409a"


async def test_a_poll_stays_on_the_car_shown_once_unplugged(make_coord) -> None:
    coord = _on(make_coord, "S-409a")
    both = {"devices": [_tesla(AWAY), _skoda(AWAY)], "flexPlannedDispatches": []}
    with _answers(coord, both) as query:
        out = await coord._async_update_data()
    assert out["devices"][0]["id"] == "S-409a"
    query.assert_awaited_once()  # The combined request was for the car kept


async def test_a_poll_that_fails_part_way_moves_nothing(make_coord) -> None:
    coord = _on(make_coord, "T-3df0")
    moved = {"devices": [_tesla(AWAY), _skoda(MANAGED)], "flexPlannedDispatches": []}
    with _answers(coord, moved, UpdateFailed("down")), pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert coord.device_id == coord.shown_vehicle_id == "T-3df0"


async def test_the_car_is_kept_through_an_answer_with_no_car(make_coord) -> None:
    coord = _on(make_coord, "S-409a")
    none = UpdateFailed(f"GraphQL errors: {coord_mod.NO_DEVICE_ERROR}")
    with _answers(coord, none, none):
        coord.data = await coord._async_update_data()
    assert coord.device_id is None
    assert coord.shown_vehicle_id == "S-409a"
    # Then both, neither being charged: still the Skoda, not E.ON's first
    with _answers(
        coord,
        {"devices": [_tesla(AWAY), _skoda(AWAY)]},
        {"flexPlannedDispatches": []},
    ):
        out = await coord._async_update_data()
    assert out["devices"][0]["id"] == coord.device_id == "S-409a"


def test_the_preferences_read_asks_for_each_cars_state() -> None:
    assert "status { isSuspended currentState }" in QUERY_DEVICE_PREFERENCES


SLOT = {
    "start": "2099-01-01T01:00:00+00:00",
    "end": "2099-01-01T02:00:00+00:00",
    "type": "SMART",
    "energyAddedKwh": "-7.0",
}


@pytest.mark.parametrize(
    "held, now, fired",
    [
        ([], [SLOT], 1),  # Planned by the time the entities moved to it
        ([SLOT], [SLOT], 0),  # The plan its own device showed already
        ([], [], 0),
        (None, [SLOT], 0),  # Its plan had never been read
        ("unseen", [SLOT], 0),  # A car not seen before
    ],
)
async def test_a_plan_new_with_the_move_is_announced(
    hass, make_coord, held, now, fired
) -> None:
    coord = _on(make_coord, "T-3df0")
    other = {"id": "S-409a", "plan": held}
    old = {
        "devices": [TESLA, SKODA],
        "ev_fleet": [
            {"id": "T-3df0", "plan": []},
            *([other] if held != "unseen" else []),
        ],
    }
    coord._announced_plan = [{**SLOT, "end": "2099-01-01T03:00:00+00:00"}]
    coord._plan_emptied = True
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    coord._note_plan_change(old, {"devices": [SKODA], "flexPlannedDispatches": now})
    await hass.async_block_till_done()
    assert len(events) == fired
    if fired:
        assert events[0].data["device_id"] == "S-409a"
        assert events[0].data["previous_slots"] == []


async def test_a_plan_emptied_with_the_move_waits_for_the_next_poll(
    hass, make_coord
) -> None:
    coord = _on(make_coord, "T-3df0")
    coord._plan_emptied = True  # The Tesla's, which says nothing of the Skoda's
    old = {"devices": [TESLA], "ev_fleet": [{"id": "S-409a", "plan": [SLOT]}]}
    new = {"devices": [SKODA], "flexPlannedDispatches": []}
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    coord._note_plan_change(old, new)
    await hass.async_block_till_done()
    assert events == []
    coord._note_plan_change(new, new)
    await hass.async_block_till_done()
    assert len(events) == 1


async def test_each_car_has_its_own_link_repair(hass, make_coord) -> None:
    coord = _on(make_coord, "S-409a")
    entry_id = coord._entry.entry_id
    registry = ir.async_get(hass)

    def repair(car):
        issue_id = coord_mod.vehicle_link_issue_id(entry_id, car)
        return registry.async_get_issue(DOMAIN, issue_id)

    # The one-per-entry repair an earlier version raised is cleared
    old = f"vehicle_link_problem_{entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        old,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="vehicle_link_problem",
    )
    charger = {**_tesla("LOST_CONNECTION"), "id": "CP1", "deviceType": "CP"}
    coord._update_vehicle_link_issue(
        {"devices": [charger, _skoda(MANAGED), _tesla("LOST_CONNECTION")]}
    )
    assert repair("T-3df0").translation_placeholders["vehicle"] == "Tesla Model 3"
    assert repair("S-409a") is None and repair("CP1") is None
    assert registry.async_get_issue(DOMAIN, old) is None

    # Ignoring one car's doesn't hide the other's
    ir.async_ignore_issue(
        hass, DOMAIN, coord_mod.vehicle_link_issue_id(entry_id, "T-3df0"), True
    )
    coord._update_vehicle_link_issue(
        {"devices": [_skoda("LOST_CONNECTION"), _tesla("LOST_CONNECTION")]}
    )
    assert repair("S-409a").dismissed_version is None
    assert repair("T-3df0").dismissed_version is not None

    coord._update_vehicle_link_issue({"devices": [_skoda(MANAGED), _tesla()]})
    assert repair("T-3df0") is None and repair("S-409a") is None


# ── Actions go to the car E.ON is on, and stay on it ────────────────────────

# The Tesla is on screen; E.ON has moved to the Skoda since the last poll
SHOWN = {"devices": [_tesla(MANAGED), _skoda(AWAY)]}
MOVED = {"devices": [_tesla(AWAY), _skoda(MANAGED)]}


async def test_an_action_goes_to_the_car_e_on_moved_to(make_coord) -> None:
    coord = _on(make_coord, "T-3df0", *SHOWN["devices"])
    after = {"devices": [_tesla(AWAY), _skoda(MANAGED, soc=85)]}
    with _answers(coord, MOVED, after), _sending(coord) as mutate:
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "S-409a"
    assert result["vehicle_id"] == "S-409a"


async def test_an_action_with_none_charging_goes_to_the_car_shown(make_coord) -> None:
    # Not to the Tesla, which E.ON lists first
    coord = _on(make_coord, "S-409a", _skoda(AWAY), _tesla(AWAY))
    with (
        _answers(
            coord,
            {"devices": [_tesla(AWAY), _skoda(AWAY)]},
            {"devices": [_tesla(AWAY), _skoda(AWAY, soc=85)]},
        ),
        _sending(coord) as mutate,
    ):
        await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "S-409a"


async def test_a_replan_stays_on_its_car_when_e_on_moves(make_coord) -> None:
    # E.ON moves to the Skoda right after the nudge
    coord = _on(make_coord, "T-3df0", *SHOWN["devices"])
    nudged = {"devices": [_tesla(AWAY, soc=95), _skoda(MANAGED, soc=60)]}
    restored = {"devices": [_tesla(AWAY), _skoda(MANAGED, soc=60)]}
    with (
        _answers(coord, SHOWN, SHOWN, nudged, nudged, restored),
        _sending(coord) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        result = await coord.async_replan()
    sent = [c.args[1]["input"] for c in mutate.await_args_list]
    assert [(i["deviceId"], i["schedules"][0]["max"]) for i in sent] == [
        ("T-3df0", 95),
        ("T-3df0", 100),
    ]
    assert result["vehicle_id"] == "T-3df0"


async def test_a_replan_sends_nothing_if_e_on_moves_before_the_nudge(
    make_coord,
) -> None:
    coord = _on(make_coord, "T-3df0", *SHOWN["devices"])
    with (
        _answers(coord, SHOWN, MOVED),
        _sending(coord) as mutate,
        pytest.raises(ServiceValidationError, match="nothing was changed"),
    ):
        await coord.async_replan()
    mutate.assert_not_awaited()


@pytest.mark.parametrize(
    "name, wanted",
    [("Tesla Model 3", "Tesla Model 3"), ("Skoda Enyaq", "vehicle T-3df0")],
)
async def test_the_error_names_both_cars(make_coord, name, wanted) -> None:
    # Two cars with the same name are told apart by ID
    coord = _on(make_coord, "T-3df0")
    moved = {"devices": [_car("T-3df0", name, AWAY), _skoda(MANAGED)]}
    with _answers(coord, moved), pytest.raises(ServiceValidationError) as raised:
        await coord.async_set_charge_preferences(85, expected_vehicle_id="T-3df0")
    assert str(raised.value) == (
        f"The integration now follows Skoda Enyaq, not {wanted}; nothing was changed"
    )


# ── Controls only change the car shown ──────────────────────────────────────


CONTROLS = {
    "target charge": lambda c: EonNextEVSocNumber(c).async_set_native_value(85.0),
    "ready by": lambda c: EonNextEVReadyByTime(c).async_set_value(dt_time(6, 15)),
    "boost on": lambda c: _quiet(EonNextEVBoostChargeSwitch(c)).async_turn_on(),
    "boost off": lambda c: _quiet(EonNextEVBoostChargeSwitch(c)).async_turn_off(),
    "smart on": lambda c: _quiet(EonNextEVSmartControlSwitch(c)).async_turn_on(),
    "smart off": lambda c: _quiet(EonNextEVSmartControlSwitch(c)).async_turn_off(),
}


def _quiet(switch):
    switch.async_write_ha_state = lambda: None
    return switch


async def _use(coord, name, answer):
    """Use a control while E.ON answers this; any error, and the two mocks."""
    err = None
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=answer)),
        _sending(coord) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        try:
            await CONTROLS[name](coord)
        except HomeAssistantError as raised:
            err = raised
    return err, mutate, refresh


@pytest.mark.parametrize("name", CONTROLS)
@pytest.mark.parametrize(
    "answer, says",
    [
        (MOVED, "The integration now follows Skoda Enyaq, not Tesla Model 3"),
        ({"devices": []}, "E.ON Next has no car linked"),
    ],
)
async def test_a_control_doesnt_change_a_car_that_isnt_shown(
    make_coord, name, answer, says
) -> None:
    coord = _on(make_coord, "T-3df0", *SHOWN["devices"])
    err, mutate, refresh = await _use(coord, name, answer)
    assert isinstance(err, ServiceValidationError)
    assert says in str(err)
    mutate.assert_not_awaited()
    refresh.assert_awaited_once_with()


@pytest.mark.parametrize("name", CONTROLS)
async def test_a_car_appearing_after_a_poll_with_none_isnt_changed(
    make_coord, name
) -> None:
    # The last poll found no car, so the last one followed is what counts
    coord = _on(make_coord, "T-3df0")
    coord.data = {"devices": []}
    err, mutate, _ = await _use(coord, name, {"devices": [_skoda()]})
    assert "Skoda Enyaq, not vehicle T-3df0" in str(err)
    mutate.assert_not_awaited()


@pytest.mark.parametrize("name", ["boost on", "boost off", "smart on", "smart off"])
async def test_a_switch_acts_on_the_car_shown(make_coord, name) -> None:
    coord = _on(make_coord, "T-3df0", *SHOWN["devices"])
    err, mutate, _ = await _use(coord, name, SHOWN)
    assert err is None
    assert mutate.await_args.args[1]["deviceId"] == "T-3df0"


@pytest.mark.parametrize(
    "name, sent", [("target charge", ("04:00", 85)), ("ready by", ("06:15", 100))]
)
async def test_a_setting_is_changed_on_the_car_shown(make_coord, name, sent) -> None:
    coord = _on(make_coord, "T-3df0", *SHOWN["devices"])
    kept = _held(_week(f"{sent[0]}:00", sent[1]), "T-3df0")["devices"][0]
    after = {"devices": [{**_tesla(MANAGED), "preferences": kept["preferences"]}]}
    with (
        _answers(coord, SHOWN, after),
        _sending(coord) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        await CONTROLS[name](coord)
    asked = mutate.await_args.args[1]["input"]
    assert asked["deviceId"] == "T-3df0"
    assert (asked["schedules"][0]["time"][:5], asked["schedules"][0]["max"]) == sent


# ── Waiting for a plan after E.ON moved to another car ──────────────────────


async def _wait_on(coord, car, polled):
    """Wait for car's plan while polls set device_id to each of polled in turn."""
    polls = iter(polled)

    async def look(_device_id):
        coord.device_id = next(polls)
        return []

    with (
        patch.object(coord, "async_planned_dispatches", AsyncMock(side_effect=look)),
        patch.object(coord_mod.asyncio, "sleep", AsyncMock()),
    ):
        return await coord.async_wait_for_new_plan(None, car)


@pytest.mark.parametrize(
    "polled",
    [
        ["A", "A"],  # no poll has got through yet (rate limited, say)
        ["A", "B"],  # a poll finds the car written to
        ["B", "B"],
    ],
)
async def test_a_car_moved_to_before_the_wait_isnt_a_switch(make_coord, polled) -> None:
    # The last poll saw A; E.ON was on B by the time of the write
    coord = _on(make_coord, "A")
    assert (await _wait_on(coord, "B", polled))["settled"] is True


@pytest.mark.parametrize("polled", [["C"], [None], ["B", "A"], ["B", "C"]])
async def test_a_switch_during_the_wait_is_still_reported(make_coord, polled) -> None:
    coord = _on(make_coord, "A")
    with pytest.raises(HomeAssistantError, match="switched to another car"):
        await _wait_on(coord, "B", polled)


# ── Older installs: the device keeps its name ───────────────────────────────


@pytest.mark.parametrize(
    "registered, cars, expected",
    [
        ("Tesla Model 3", [SKODA, TESLA], "Tesla Model 3"),  # the entities moved on
        ("Tesla Model 3", [SKODA], "Skoda Enyaq"),  # that car has gone
        (None, [SKODA, TESLA], "Skoda Enyaq"),  # not set up before
        (None, [{**SKODA, "name": None}], "E.ON Next EV"),
        (None, [{**SKODA, "name": ""}], "E.ON Next EV"),
    ],
)
async def test_a_device_named_after_a_car_keeps_its_name(
    hass, make_coord, registered, cars, expected
) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_NAME_DEVICE_AFTER_VEHICLE: True})
    if hass.config_entries.async_get_entry(coord._entry.entry_id) is None:
        coord._entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    # Another of the entry's devices, with a name that must not be picked up
    registry.async_get_or_create(
        config_entry_id=coord._entry.entry_id,
        identifiers={(DOMAIN, "other")},
        name="Skoda Enyaq",
    )
    if registered:
        registry.async_get_or_create(
            config_entry_id=coord._entry.entry_id,
            identifiers={(DOMAIN, ACCOUNT)},
            name=registered,
        )
    coord.data = {"devices": cars}
    assert coord.device_info["name"] == expected


# ── Last Charging Session ───────────────────────────────────────────────────


def _sessions(dev_id, start):
    car = _ev(dev_id)
    car["chargingSessions"] = {"edges": [{"node": {"start": start}}]}
    return car


HISTORY = {"devices": [_sessions("S-409a", "skoda"), _sessions("T-3df0", "tesla")]}


@pytest.mark.parametrize(
    "shown, sessions",
    [
        ([TESLA, SKODA], ["tesla"]),
        ([SKODA, TESLA], ["skoda"]),
        # Not in E.ON's history: none, rather than another car's
        ([_ev("K-0001"), SKODA], []),
        # E.ON briefly has no car: the last one followed
        ([], ["tesla"]),
    ],
)
async def test_history_is_the_car_shown(hass, make_coord, shown, sessions) -> None:
    coord = _on(make_coord, "T-3df0")
    coord.data = {"devices": shown}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with _answers(coord, HISTORY):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == sessions
    # Each car's own sessions are there whichever is shown
    assert {
        c["id"]: [s["start"] for s in c["sessions"]] for c in data["fleet_sessions"]
    } == {"S-409a": ["skoda"], "T-3df0": ["tesla"]}


async def test_the_sessions_move_with_the_entities(hass, make_coord) -> None:
    coord = _on(make_coord, "S-409a", SKODA, TESLA)
    history = EonNextChargingHistoryCoordinator(hass, coord)
    seen = []
    history.async_add_listener(
        lambda: seen.append([s["start"] for s in history.data["sessions"]])
    )
    history.follow_car()  # Nothing fetched yet
    assert history.data is None

    with _answers(coord, HISTORY) as query:
        history.data = before = await history._async_update_data()
        history.follow_car()  # The same car
        coord.data = {"devices": []}
        history.follow_car()  # E.ON briefly has none
        assert seen == []
        coord.data = {"devices": [TESLA, SKODA]}
        history.follow_car()
        history.follow_car()
    # At once, without asking E.ON again; everything else stays
    assert seen == [["tesla"]]
    query.assert_awaited_once()
    assert {**history.data, "sessions": before["sessions"]} == before


async def test_a_car_added_since_the_last_fetch_is_asked_about_once(
    hass, make_coord
) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with _answers(coord, {"devices": [_sessions("T-3df0", "tesla")]}):
        history.data = await history._async_update_data()
    with patch.object(history, "async_request_refresh", AsyncMock()) as refresh:
        history.follow_car()
        coord.data = {"devices": [SKODA, TESLA]}
        history.follow_car()
        history.follow_car()  # Still not there: left to the next poll
        await hass.async_block_till_done()
    refresh.assert_awaited_once_with()
    assert history.data["sessions"] == []


async def test_an_added_cars_sessions_show_once_fetched(hass, make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with _answers(coord, {"devices": [_sessions("T-3df0", "tesla")]}, HISTORY):
        history.data = await history._async_update_data()
        coord.data = {"devices": [SKODA, TESLA]}
        history.follow_car()
        await hass.async_block_till_done()
    assert [s["start"] for s in history.data["sessions"]] == ["skoda"]
    await history.async_shutdown()


async def test_history_fetched_during_a_move_is_the_new_cars(hass, make_coord) -> None:
    coord = _on(make_coord, "S-409a", SKODA, TESLA)
    history = EonNextChargingHistoryCoordinator(hass, coord)

    async def answer(*_):
        coord.data = {"devices": [TESLA, SKODA]}
        return HISTORY

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == ["tesla"]


async def test_a_plan_never_read_isnt_taken_for_no_plan(hass, make_coord) -> None:
    # The Skoda's plan can't be read on the first poll, then E.ON moves to it
    coord = _on(make_coord, "T-3df0")
    events = async_capture_events(hass, EVENT_PLAN_CHANGED)
    first = {"devices": [_tesla(MANAGED), _skoda()], "flexPlannedDispatches": []}
    with _answers(coord, first, UpdateFailed("down")):
        coord.data = await coord._async_update_data()
    moved = {"devices": [_tesla(AWAY), _skoda(MANAGED)], "flexPlannedDispatches": []}
    with _answers(coord, moved, {"flexPlannedDispatches": [SLOT]}):
        coord.data = await coord._async_update_data()
    await hass.async_block_till_done()
    assert coord.device_id == "S-409a"
    assert events == []


def test_a_car_no_longer_listed_is_said_so() -> None:
    with pytest.raises(
        ServiceValidationError,
        match=r"^E\.ON Next no longer lists this car; nothing was changed$",
    ):
        coord_mod._listed_car({"devices": [SKODA]}, "T-3df0")


async def test_moving_to_another_car_starts_quick_polling(make_coord) -> None:
    # Both only ready and with no plan: the car itself is all that's different
    coord = _on(make_coord, "T-3df0")
    coord._adaptive = True
    coord._adapt_interval({"devices": [_tesla(), _skoda(AWAY)]})
    coord._adapt_interval({"devices": [_tesla(), _skoda(AWAY)]})
    assert coord._busy_until is None
    coord._adapt_interval({"devices": [_skoda(), _tesla(AWAY)]})
    assert coord._busy_until is not None


# ── Cars paused from the Smart Charging switch ──────────────────────────────


def _paused(car, state="SMART_CONTROL_OFF", suspended=True):
    return {**car, "status": {"currentState": state, "isSuspended": suspended}}


def _pause(coord, car):
    """Paused from the switch, and since reported by E.ON."""
    coord.set_pause(car, 0.0)


def _resumed(mutate):
    return [
        (c.args[1]["deviceId"], c.args[1]["action"]) for c in mutate.await_args_list
    ]


async def _switch(coord, on, answer, error=None):
    switch = _quiet(EonNextEVSmartControlSwitch(coord))
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=answer)),
        patch.object(
            coord, "async_graphql_mutation", AsyncMock(side_effect=error)
        ) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        await (switch.async_turn_on() if on else switch.async_turn_off())
    return switch, mutate


async def test_turning_the_switch_back_on_resumes_the_car_it_paused(
    make_coord,
) -> None:
    coord = _on(make_coord, "T-3df0", TESLA, SKODA)
    await _switch(coord, False, {"devices": [TESLA, SKODA]})
    assert coord.paused_vehicles == {"T-3df0"}

    # E.ON takes on the Skoda, and the entities move to it
    moved = {"devices": [_paused(TESLA), _skoda(MANAGED)]}
    coord.data = coord_mod._with_legacy_keys(coord._followed_first(moved))
    coord._remember_device_id("S-409a")
    switch, mutate = await _switch(coord, True, moved)
    assert _resumed(mutate) == [("T-3df0", "UNSUSPEND")]
    assert coord.paused_vehicles == frozenset()
    # The car shown wasn't changed, so nothing is assumed about it
    assert not switch.assumed_state


async def test_turning_on_leaves_a_car_its_own_switch_turned_off(
    make_coord,
) -> None:
    # The Skoda, shown, was turned off with its own switch; the Tesla by this one
    coord = _on(make_coord, "S-409a", SKODA, TESLA)
    coord.set_pause("T-3df0", 0.0)
    switch, mutate = await _switch(
        coord, True, {"devices": [_paused(SKODA), _paused(TESLA)]}
    )
    assert _resumed(mutate) == [("T-3df0", "UNSUSPEND")]
    assert not switch.assumed_state


async def test_a_car_resumed_elsewhere_is_forgotten(make_coord) -> None:
    coord = _on(make_coord, "S-409a", SKODA, TESLA)
    _pause(coord, "T-3df0")
    _pause(coord, "GONE")
    _, mutate = await _switch(coord, True, {"devices": [SKODA, TESLA]})
    # Nothing the switch paused needs resuming: the car shown, as before
    assert _resumed(mutate) == [("S-409a", "UNSUSPEND")]
    assert coord.paused_vehicles == frozenset()


async def test_an_answer_with_no_cars_forgets_nothing(make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    _pause(coord, "T-3df0")
    with pytest.raises(ServiceValidationError):
        await _switch(coord, True, {"devices": []})
    assert coord.paused_vehicles == {"T-3df0"}


async def test_a_failed_resume_is_reported_and_remembered(make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    _pause(coord, "T-3df0")
    with pytest.raises(HomeAssistantError, match="Couldn't resume E.ON smart"):
        await _switch(
            coord,
            True,
            {"devices": [_paused(TESLA)]},
            error=HomeAssistantError("rate limited"),
        )
    assert coord.paused_vehicles == {"T-3df0"}


async def test_the_entities_stay_on_a_car_the_switch_paused(make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA, SKODA)
    listed = {"devices": [_paused(TESLA), SKODA]}
    assert coord._followed_first(listed)["devices"][0]["id"] == "S-409a"
    _pause(coord, "T-3df0")
    assert coord._followed_first(listed)["devices"][0]["id"] == "T-3df0"


async def test_one_refused_car_doesnt_leave_the_others_paused(make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA, SKODA)
    _pause(coord, "S-409a")
    _pause(coord, "T-3df0")
    switch = _quiet(EonNextEVSmartControlSwitch(coord))
    listed = {"devices": [_paused(TESLA), _paused(SKODA)]}
    refused = [HomeAssistantError("refused"), None]
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=listed)),
        patch.object(
            coord, "async_graphql_mutation", AsyncMock(side_effect=refused)
        ) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
        pytest.raises(HomeAssistantError, match="smart charging: Skoda Enyaq: refused"),
    ):
        await switch.async_turn_on()
    assert _resumed(mutate) == [("S-409a", "UNSUSPEND"), ("T-3df0", "UNSUSPEND")]
    refresh.assert_awaited_once_with()
    assert coord.paused_vehicles == {"S-409a"}
    # The car shown did resume
    assert switch.is_on is True and switch.assumed_state


async def _poll(coord, *cars):
    async def answer(query, *_):
        plan = {"flexPlannedDispatches": []}
        return plan if query == QUERY_DISPATCHES else {"devices": list(cars), **plan}

    with patch.object(coord, "async_graphql_query", answer):
        return await coord._async_update_data()


async def test_a_poll_forgets_a_car_resumed_elsewhere(make_coord) -> None:
    coord = _on(make_coord, "T-3df0")
    _pause(coord, "T-3df0")
    await _poll(coord, _paused(TESLA), SKODA)
    assert coord.paused_vehicles == {"T-3df0"}
    # Resumed in the E.ON app, then paused there again: not the switch's any more
    await _poll(coord, TESLA, SKODA)
    assert coord.paused_vehicles == frozenset()
    out = await _poll(coord, _paused(TESLA), SKODA)
    assert out["devices"][0]["id"] == "S-409a"


async def test_a_new_pause_waits_for_e_on_to_report_it(make_coord, freezer) -> None:
    coord = _on(make_coord, "T-3df0")
    with coord.pausing("T-3df0"):
        pass
    # E.ON is slow: neither a poll nor turning straight back on forgets it
    await _poll(coord, TESLA, SKODA)
    assert coord.paused_vehicles == {"T-3df0"}
    _, mutate = await _switch(coord, True, {"devices": [TESLA, SKODA]})
    assert _resumed(mutate) == [("T-3df0", "UNSUSPEND")]

    # Never reported: forgotten once the wait is up
    with coord.pausing("T-3df0"):
        pass
    freezer.tick(PAUSE_CONFIRM_SECONDS + 1)
    await _poll(coord, TESLA, SKODA)
    assert coord.paused_vehicles == frozenset()


async def test_once_reported_a_resume_is_believed_at_once(make_coord) -> None:
    coord = _on(make_coord, "T-3df0")
    with coord.pausing("T-3df0"):
        pass
    await _poll(coord, _paused(TESLA), SKODA)
    await _poll(coord, TESLA, SKODA)
    assert coord.paused_vehicles == frozenset()


@pytest.mark.parametrize(
    "error, kept",
    [
        (coord_mod.GraphQLError("no"), False),
        (coord_mod.NotSentError("paused"), False),
        (UpdateFailed("Timed out waiting for E.ON Next"), True),
    ],
)
async def test_a_refused_pause_isnt_remembered(make_coord, error, kept) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    with pytest.raises(HomeAssistantError):
        await _switch(coord, False, {"devices": [TESLA]}, error=error)
    assert coord.paused_vehicles == ({"T-3df0"} if kept else frozenset())
    # One already remembered is kept either way
    coord.set_pause("T-3df0", 0.0)
    with pytest.raises(HomeAssistantError):
        await _switch(coord, False, {"devices": [TESLA]}, error=error)
    assert coord.paused_vehicles == {"T-3df0"}


async def test_an_ignored_link_repair_stays_ignored(hass, make_coord) -> None:
    coord = _on(make_coord, "S-409a")
    entry_id = coord._entry.entry_id
    old = f"vehicle_link_problem_{entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        old,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="vehicle_link_problem",
    )
    ir.async_ignore_issue(hass, DOMAIN, old, True)
    coord._update_vehicle_link_issue(
        {"devices": [_skoda("LOST_CONNECTION"), _tesla("LOST_CONNECTION")]}
    )
    registry = ir.async_get(hass)

    def dismissed(car):
        issue_id = coord_mod.vehicle_link_issue_id(entry_id, car)
        return registry.async_get_issue(DOMAIN, issue_id).dismissed_version

    # Two cars: no telling which it was for
    assert dismissed("S-409a") is None and dismissed("T-3df0") is None
    assert registry.async_get_issue(DOMAIN, old) is None


async def test_a_poll_during_a_pause_request_forgets_nothing(make_coord) -> None:
    coord = _on(make_coord, "T-3df0")
    with coord.pausing("T-3df0"):
        # E.ON may not show the pause yet
        await _poll(coord, TESLA, SKODA)
    assert coord.paused_vehicles == {"T-3df0"}


async def test_a_poll_sent_before_a_pause_forgets_nothing(make_coord) -> None:
    coord = _on(make_coord, "T-3df0")

    async def overtaken(*_):
        _pause(coord, "T-3df0")
        return {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}

    with patch.object(coord, "async_graphql_query", overtaken):
        await coord._async_update_data()
    assert coord.paused_vehicles == {"T-3df0"}


async def test_a_link_repairs_id_doesnt_hold_e_ons_id() -> None:
    issue_id = coord_mod.vehicle_link_issue_id("entry", "T-3df0")
    assert "T-3df0" not in issue_id
    assert issue_id != coord_mod.vehicle_link_issue_id("entry", "S-409a")


async def test_a_resume_that_cant_read_the_cars_says_so(make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    _pause(coord, "T-3df0")
    switch = _quiet(EonNextEVSmartControlSwitch(coord))
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=UpdateFailed("down"))
        ),
        _sending(coord) as mutate,
        pytest.raises(HomeAssistantError, match="smart charging: down"),
    ):
        await switch.async_turn_on()
    mutate.assert_not_awaited()
    assert coord.paused_vehicles == {"T-3df0"}


async def test_a_new_pause_survives_a_restart(make_coord, freezer) -> None:
    coord = _on(make_coord, "T-3df0")
    with coord.pausing("T-3df0"):
        pass
    restarted = make_coord(entry=coord._entry)
    await _poll(restarted, TESLA, SKODA)
    assert restarted.paused_vehicles == {"T-3df0"}


@pytest.mark.parametrize("error", [coord_mod.GraphQLError("no"), None])
async def test_a_refused_pause_leaves_the_wait_as_it_was(make_coord, error) -> None:
    coord = _on(make_coord, "T-3df0")
    with coord.pausing("T-3df0"):
        pass
    record = coord.pause_record("T-3df0")
    with pytest.raises(HomeAssistantError):
        await _switch(
            coord,
            False,
            {"devices": [TESLA]},
            error=error or coord_mod.NotSentError("paused"),
        )
    assert coord.pause_record("T-3df0") == record


def _status(status):
    return aiohttp.ClientResponseError(Mock(), (), status=status, message="x")


@pytest.mark.parametrize(
    "error, cause, certain",
    [
        (coord_mod.TokenRefreshError("t"), None, True),
        (ConfigEntryAuthFailed("key"), None, True),
        (UpdateFailed("429"), _status(429), True),
        (UpdateFailed("403"), _status(403), True),
        (UpdateFailed("down"), aiohttp.ClientConnectorError(Mock(), OSError()), True),
        (UpdateFailed("connect"), aiohttp.ConnectionTimeoutError(), True),
        (UpdateFailed("read"), aiohttp.SocketTimeoutError(), False),
        (UpdateFailed("408"), _status(408), False),
        (UpdateFailed("500"), _status(500), False),
        (UpdateFailed("lost"), aiohttp.ServerDisconnectedError(), False),
        (UpdateFailed("slow"), TimeoutError(), False),
    ],
)
def test_which_failures_certainly_changed_nothing(error, cause, certain) -> None:
    error.__cause__ = cause
    assert coord_mod.not_applied(error) is certain
    assert coord_mod.not_applied(None) is False


@pytest.mark.parametrize(
    "failure",
    [aiohttp.ClientConnectionError("reset"), aiohttp.ClientPayloadError("cut")],
)
async def test_any_dropped_token_refresh_is_a_token_error(make_coord, failure) -> None:
    coord = _on(make_coord, "T-3df0")
    with (
        patch.object(coord_mod, "async_obtain_token", AsyncMock(side_effect=failure)),
        pytest.raises(coord_mod.TokenRefreshError),
    ):
        await coord._do_token_refresh()


async def test_an_ignored_link_repair_carries_over_with_one_car(
    hass, make_coord
) -> None:
    coord = _on(make_coord, "T-3df0")
    entry_id = coord._entry.entry_id
    old = f"vehicle_link_problem_{entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        old,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="vehicle_link_problem",
    )
    ir.async_ignore_issue(hass, DOMAIN, old, True)
    coord._update_vehicle_link_issue({"devices": [_tesla("LOST_CONNECTION")]})
    issue_id = coord_mod.vehicle_link_issue_id(entry_id, "T-3df0")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id).dismissed_version


def test_a_suspended_car_with_an_alert_stays_on_screen() -> None:
    alerted = {**_tesla("SMART_CONTROL_OFF"), "alerts": [{"message": "Reconnect"}]}
    data = {"devices": [alerted, SKODA]}
    assert coord_mod._car_to_follow(data, "T-3df0") == "T-3df0"


async def test_the_switch_names_the_cars_it_paused(make_coord) -> None:
    coord = _on(make_coord, "S-409a", SKODA, TESLA)
    switch = EonNextEVSmartControlSwitch(coord)
    assert switch.extra_state_attributes == {"paused_vehicles": []}
    _pause(coord, "T-3df0")
    _pause(coord, "GONE")
    assert switch.extra_state_attributes == {
        "paused_vehicles": ["GONE", "Tesla Model 3"]
    }


async def test_the_paused_list_is_written_when_it_changes(hass, make_coord) -> None:
    coord = _on(make_coord, "T-3df0", TESLA)
    switch = EonNextEVSmartControlSwitch(coord)
    switch.hass = hass
    written = Mock()
    switch.async_write_ha_state = written
    await switch.async_added_to_hass()

    # A car's own switch, say, between polls
    _pause(coord, "T-3df0")
    coord.forget_pause("T-3df0")
    assert written.call_count == 2

    for remove in switch._on_remove:
        remove()
    _pause(coord, "T-3df0")
    assert written.call_count == 2
