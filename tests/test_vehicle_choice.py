"""Tests for choosing which of the account's cars the EV entities follow.

E.ON can keep more than one car registered for smart charging on an account.
Without a choice (Automatic) the integration follows the car E.ON can smart
charge now; the Vehicle Choice select can pin one instead, and every read and
write follows.
"""

from __future__ import annotations

import asyncio
from datetime import time as dt_time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
from test_auth_and_coordinator import (  # noqa: F401
    ACCOUNT,
    BASE_DATA,
    DISPATCHES,
    _ev,
    make_coord,
)
from test_preferences import _held, _week

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home import select as select_mod
from custom_components.eon_next_home.const import (
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    CONF_VEHICLE_ID,
    DOMAIN,
    EVENT_PREFERENCES_CHANGED,
    QUERY_DEVICE_PREFERENCES,
    QUERY_DISPATCHES,
)
from custom_components.eon_next_home.history import EonNextChargingHistoryCoordinator
from custom_components.eon_next_home.number import EonNextEVSocNumber
from custom_components.eon_next_home.select import (
    AUTOMATIC,
    EonNextEVVehicleSelect,
    vehicle_options,
)
from custom_components.eon_next_home.switch import (
    EonNextEVBoostChargeSwitch,
    EonNextEVSmartControlSwitch,
)
from custom_components.eon_next_home.time import EonNextEVReadyByTime

CHARGER = {"id": "CP1", "name": "Charger", "deviceType": "CHARGE_POINTS"}


def _car(dev_id, name):
    return {**_ev(dev_id), "name": name}


TESLA, SKODA = _car("T-3df0", "Tesla Model 3"), _car("S-409a", "Skoda Enyaq")


REAL_FLEET = coord_mod.EonNextEVCoordinator._async_fleet


@pytest.fixture(autouse=True)
def fleet_plans():
    """#81 also reads each other car's own plan in a poll (_async_fleet).

    These tests count and check the queries for the car followed, so that
    extra read is stood in for here; test_each_car_keeps_its_own_plan below
    runs the real one alongside Vehicle Choice.
    """
    with patch.object(
        coord_mod.EonNextEVCoordinator,
        "_async_fleet",
        AsyncMock(return_value=[]),
    ) as fleet:
        yield fleet


async def test_each_car_keeps_its_own_plan(make_coord) -> None:
    # The Tesla is pinned and E.ON lists the Skoda first: the poll's own
    # dispatches are fetched for the Tesla, and the Skoda's are read for it
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    skoda_plan = [{"start": "s", "end": "e", "type": "SMART"}]

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            plan = DISPATCHES[:1] if variables["deviceId"] == "T-3df0" else skoda_plan
            return {"flexPlannedDispatches": plan}
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": skoda_plan}

    with (
        patch.object(coord_mod.EonNextEVCoordinator, "_async_fleet", REAL_FLEET),
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
    ):
        out = await coord._async_update_data()
    plans = {c["id"]: c["plan"] for c in out["ev_fleet"]}
    assert out["flexPlannedDispatches"] == DISPATCHES[:1]
    assert plans == {"T-3df0": DISPATCHES[:1], "S-409a": skoda_plan}


# ── _chosen_first ───────────────────────────────────────────────────────────


def test_no_choice_leaves_the_data_alone() -> None:
    data = {"devices": [SKODA, TESLA]}
    assert coord_mod._chosen_first(data, None) is data


def test_no_choice_leaves_a_device_without_an_id_where_it_is() -> None:
    data = {"devices": [SKODA, {"deviceType": "ELECTRIC_VEHICLES"}]}
    assert coord_mod._chosen_first(data, None) is data


def test_the_chosen_car_goes_first_and_the_rest_keep_their_order() -> None:
    data = {"devices": [SKODA, CHARGER, TESLA], "other": 1}
    out = coord_mod._chosen_first(data, "T-3df0")
    assert out == {"devices": [TESLA, SKODA, CHARGER], "other": 1}
    assert data["devices"] == [SKODA, CHARGER, TESLA]  # not changed in place


def test_a_chosen_car_that_has_gone_falls_back_to_e_ons_order() -> None:
    data = {"devices": [SKODA, TESLA]}
    assert coord_mod._chosen_first(data, "GONE") is data


@pytest.mark.parametrize("data", [{}, {"devices": None}, {"devices": []}])
def test_no_devices(data) -> None:
    assert coord_mod._chosen_first(data, "T-3df0") is data


# ── Coordinator ─────────────────────────────────────────────────────────────


async def test_the_choice_is_loaded_from_the_entry(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    assert coord.chosen_vehicle_id == "T-3df0"
    assert make_coord().chosen_vehicle_id is None


async def test_ev_vehicles_lists_only_cars(make_coord) -> None:
    coord = make_coord()
    assert coord.ev_vehicles == []
    coord.data = {"devices": [CHARGER, SKODA, TESLA]}
    assert coord.ev_vehicles == [SKODA, TESLA]


async def test_a_poll_follows_the_chosen_car(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    # The stored ID is DEV1, so the combined request comes back for the wrong
    # car and its dispatches are fetched again for the chosen one
    q = AsyncMock(
        side_effect=[
            {"devices": [SKODA, TESLA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": DISPATCHES[:1]},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert [d["id"] for d in out["devices"]] == ["T-3df0", "S-409a"]
    assert out["registeredKrakenflexDevice"]["krakenflexDeviceId"] == "T-3df0"
    assert q.await_args_list[1].args == (QUERY_DISPATCHES, {"deviceId": "T-3df0"})
    assert coord.device_id == "T-3df0"
    assert coord._entry.data[CONF_DEVICE_ID] == "T-3df0"


async def test_without_a_choice_a_poll_takes_e_ons_first_car(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    q = AsyncMock(
        side_effect=[
            {"devices": [SKODA, TESLA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert out["registeredKrakenflexDevice"]["krakenflexDeviceId"] == "S-409a"


async def test_a_write_goes_to_the_chosen_car(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})

    def both(soc):
        # E.ON lists the Skoda first
        skoda = _held(_week(), "S-409a")["devices"]
        tesla = _held(_week(soc=soc), "T-3df0")["devices"]
        return {"devices": skoda + tesla}

    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[both(100), both(85)])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "T-3df0"
    assert result["vehicle_id"] == "T-3df0"


def _listed(*cars):
    """A fresh GetDevicePreferences answer listing these devices."""
    return AsyncMock(return_value={"devices": list(cars)})


async def test_choosing_a_car_stores_it_then_refreshes(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}

    async def poll():
        # Stored before the refresh, which doesn't hold up writes
        assert coord.chosen_vehicle_id == "T-3df0"
        assert coord._entry.data[CONF_VEHICLE_ID] == "T-3df0"
        assert not coord._prefs_lock.locked()

    query = _listed(SKODA, TESLA)
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_refresh", AsyncMock(side_effect=poll)) as refresh,
    ):
        await coord.async_choose_vehicle("T-3df0")
    query.assert_awaited_once_with(QUERY_DEVICE_PREFERENCES, {"accountNumber": ACCOUNT})
    refresh.assert_awaited_once_with()
    assert coord.chosen_vehicle_id == "T-3df0"
    assert coord._entry.data[CONF_DEVICE_ID] == "T-3df0"  # its ID too


async def test_the_chosen_car_is_shown_before_the_refresh(make_coord) -> None:
    # Even if the refresh is rate limited and keeps what it holds, what's
    # shown is the chosen car, never the one before
    coord = make_coord()
    coord.data = {
        "devices": [SKODA, TESLA],
        "flexPlannedDispatches": [{"start": "a", "end": "b", "type": "SMART"}],
    }
    coord._announced_plan, coord._plan_emptied = [{"start": "a"}], True
    seen = []
    coord.async_add_listener(lambda: seen.append(coord.ev_device_id))
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert seen == ["T-3df0"]
    assert coord.ev_device_id == "T-3df0"
    # The Skoda's plan isn't the Tesla's: none until the refresh brings it
    assert coord.data["flexPlannedDispatches"] == []
    assert coord.data["plannedDispatches"] == []
    assert coord._announced_plan is None
    assert coord._plan_emptied is False


async def test_choosing_before_any_poll_shows_no_car_yet(make_coord) -> None:
    coord = make_coord()
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.ev_device_id is None
    assert coord.chosen_vehicle_id == "T-3df0"


async def test_commands_share_the_choice_lock(make_coord) -> None:
    coord = make_coord()
    assert coord.command_lock is coord._prefs_lock


@pytest.mark.parametrize(
    "listed",
    [
        # Gone from E.ON since the last poll
        [SKODA],
        # Not a car
        [SKODA, {**TESLA, "deviceType": "CHARGE_POINTS"}],
        [],
    ],
)
async def test_a_car_e_on_doesnt_list_now_changes_nothing(make_coord, listed) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    coord.data = {"devices": [SKODA, TESLA]}
    with (
        patch.object(coord, "async_graphql_query", _listed(*listed)),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
        pytest.raises(
            ServiceValidationError,
            match=r"^E\.ON Next has no car T-3df0 on this account; nothing was "
            r"changed$",
        ),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.chosen_vehicle_id == "S-409a"
    assert coord._entry.data[CONF_VEHICLE_ID] == "S-409a"
    refresh.assert_not_awaited()
    assert not coord._prefs_lock.locked()


async def test_a_choice_e_on_cant_confirm_changes_nothing(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=UpdateFailed("Rate limited")),
        ),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
        pytest.raises(UpdateFailed, match="Rate limited"),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.chosen_vehicle_id is None
    assert CONF_VEHICLE_ID not in coord._entry.data
    refresh.assert_not_awaited()


async def test_no_answer_at_all_changes_nothing(make_coord) -> None:
    coord = make_coord()
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value={})),
        pytest.raises(ServiceValidationError),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.chosen_vehicle_id is None


async def test_a_choice_waits_for_a_write_under_way(make_coord) -> None:
    # A replan holds the lock across both its steps: the restore must still
    # find the car the nudge went to
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    query = _listed(SKODA, TESLA)
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        async with coord._prefs_lock:
            task = asyncio.create_task(coord.async_choose_vehicle("T-3df0"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            query.assert_not_awaited()
            assert coord.chosen_vehicle_id is None
        await task
    assert coord.chosen_vehicle_id == "T-3df0"


# ── Charging history ────────────────────────────────────────────────────────


def _sessions(dev_id, start):
    car = _ev(dev_id)
    car["chargingSessions"] = {"edges": [{"node": {"start": start}}]}
    return car


HISTORY = {"devices": [_sessions("S-409a", "skoda"), _sessions("T-3df0", "tesla")]}


@pytest.mark.parametrize(
    "shown, sessions",
    [
        # The car shown, wherever E.ON lists it this time
        ([TESLA, SKODA], ["tesla"]),
        ([SKODA, TESLA], ["skoda"]),
        # A car E.ON's history doesn't list: none rather than another car's
        ([_ev("K-0001"), SKODA], []),
        # Nothing shown (E.ON briefly had no car) and several cars: none
        # rather than a guess
        ([], []),
    ],
)
async def test_history_is_the_car_shown(hass, make_coord, shown, sessions) -> None:
    coord = make_coord()
    coord.data = {"devices": shown}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == sessions


@pytest.mark.parametrize("shown", [[_ev("K-0001"), SKODA], []])
async def test_each_cars_own_sessions_stay_when_the_car_shown_has_none(
    hass, make_coord, shown
) -> None:
    # The EV entities' sessions go blank rather than show another car's, but
    # each car's own Last Charging Session (fleet_sessions) still has its own
    coord = make_coord()
    coord.data = {"devices": shown}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert data["sessions"] == []
    fleet = {
        c["id"]: [s["start"] for s in c["sessions"]] for c in data["fleet_sessions"]
    }
    assert fleet == {"S-409a": ["skoda"], "T-3df0": ["tesla"]}


async def test_history_with_no_car_shown_and_one_car_is_that_car(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord.data = {"devices": []}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    one = {"devices": [_sessions("S-409a", "skoda"), CHARGER]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=one)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == ["skoda"]


async def test_history_for_a_car_no_longer_shown_is_dropped(hass, make_coord) -> None:
    # The car changed while the history was fetched: follow_car has cleared
    # the old sessions, and they mustn't come back
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    history.data = None

    async def answer(*_):
        coord.data = {"devices": [TESLA, SKODA]}
        return HISTORY

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        assert await history._async_update_data() is None


async def test_history_is_fetched_again_when_the_car_changes(hass, make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with patch.object(history, "async_request_refresh", AsyncMock()) as refresh:
        history.follow_car()  # same car: nothing to do
        await hass.async_block_till_done()
        refresh.assert_not_awaited()

        history.data = {
            "sessions": [{"start": "skoda"}],
            "completed": {"total_kwh": 3.0, "slots": []},
        }
        seen = []
        history.async_add_listener(lambda: seen.append(history.data))
        coord.data = {"devices": [TESLA, SKODA]}
        history.follow_car()
        # The Skoda's sessions are gone before the Tesla's are fetched; the
        # account's completed slots stay
        assert seen == [{"sessions": [], "completed": {"total_kwh": 3.0, "slots": []}}]
        await hass.async_block_till_done()
        refresh.assert_awaited_once_with()

        history.follow_car()  # already fetched for this car
        await hass.async_block_till_done()
        refresh.assert_awaited_once_with()


async def test_a_switch_before_any_history_has_nothing_to_drop(
    hass, make_coord
) -> None:
    coord = make_coord()
    history = EonNextChargingHistoryCoordinator(hass, coord)
    coord.data = {"devices": [TESLA, SKODA]}
    seen = []
    history.async_add_listener(lambda: seen.append(history.data))
    with patch.object(history, "async_request_refresh", AsyncMock()) as refresh:
        history.follow_car()
        await hass.async_block_till_done()
    assert seen == []
    assert history.data is None
    refresh.assert_awaited_once_with()


# ── Select entity ───────────────────────────────────────────────────────────


def test_options_are_the_car_names() -> None:
    assert vehicle_options([SKODA, TESLA]) == {
        "Skoda Enyaq": "S-409a",
        "Tesla Model 3": "T-3df0",
    }
    assert vehicle_options([]) == {}


def test_cars_whose_ids_end_alike_get_the_whole_id() -> None:
    cars = [
        _car("AAAA1234", "Tesla"),
        _car("BBBB1234", "Tesla"),
        _car("CCCC5678", "Tesla"),
        _car("DDDD1234", "Skoda"),
    ]
    assert vehicle_options(cars) == {
        "Tesla (AAAA1234)": "AAAA1234",
        "Tesla (BBBB1234)": "BBBB1234",
        "Tesla (5678)": "CCCC5678",
        "Skoda": "DDDD1234",
    }


def test_a_car_named_like_a_label_doesnt_hide_another() -> None:
    cars = [
        _car("AAAA1111", "Tesla"),
        _car("BBBB2222", "Tesla"),
        _car("XXXX9999", "Tesla (1111)"),
    ]
    assert vehicle_options(cars) == {
        "Tesla (AAAA1111)": "AAAA1111",
        "Tesla (2222)": "BBBB2222",
        "Tesla (1111) (XXXX9999)": "XXXX9999",
    }


def test_labels_still_alike_are_numbered_by_id() -> None:
    cars = [
        _car("CCCC3333", "Tesla (AAAA1111)"),
        _car("AAAA1111", "Tesla"),
        _car("BBBB1111", "Tesla"),
    ]
    expected = {
        "Tesla (AAAA1111) #2": "CCCC3333",
        "Tesla (AAAA1111) #1": "AAAA1111",
        "Tesla (BBBB1111)": "BBBB1111",
    }
    assert vehicle_options(cars) == expected
    # The same labels whatever order E.ON lists the cars in
    assert vehicle_options(cars[::-1]) == expected


def test_a_number_another_car_is_called_is_skipped() -> None:
    # A fourth car is actually called "Tesla (AAAA1111) #1": every car keeps
    # an option of its own
    cars = [
        _car("CCCC3333", "Tesla (AAAA1111)"),
        _car("AAAA1111", "Tesla"),
        _car("BBBB1111", "Tesla"),
        _car("DDDD4444", "Tesla (AAAA1111) #1"),
    ]
    expected = {
        "Tesla (AAAA1111) #1": "DDDD4444",
        "Tesla (AAAA1111) #2": "AAAA1111",
        "Tesla (AAAA1111) #3": "CCCC3333",
        "Tesla (BBBB1111)": "BBBB1111",
    }
    assert vehicle_options(cars) == expected
    assert vehicle_options(cars[::-1]) == expected


def test_a_car_listed_twice_is_offered_once() -> None:
    assert vehicle_options([TESLA, SKODA, TESLA]) == {
        "Tesla Model 3": "T-3df0",
        "Skoda Enyaq": "S-409a",
    }


async def test_a_car_without_an_id_isnt_offered(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [{**SKODA, "id": None}, {**SKODA, "id": ""}, TESLA]}
    assert coord.ev_vehicles == [TESLA]
    assert vehicle_options(coord.ev_vehicles) == {"Tesla Model 3": "T-3df0"}


def test_cars_with_the_same_name_or_none_are_told_apart() -> None:
    cars = [
        _car("AAAA1111", "Tesla"),
        _car("BBBB2222", "Tesla"),
        {**_ev("CCCC3333"), "name": None},
    ]
    assert vehicle_options(cars) == {
        "Tesla (1111)": "AAAA1111",
        "Tesla (2222)": "BBBB2222",
        "Vehicle": "CCCC3333",
    }


def _entity(devices, chosen=None):
    coord = SimpleNamespace(
        data={"devices": devices},
        account_number="A-1",
        device_info={},
        chosen_vehicle_id=chosen,
        async_choose_vehicle=AsyncMock(),
        async_follow_automatically=AsyncMock(),
    )
    coord.ev_vehicles = [d for d in devices if d["deviceType"] == "ELECTRIC_VEHICLES"]
    coord.ev_device_id = coord.ev_vehicles[0]["id"] if coord.ev_vehicles else None
    return EonNextEVVehicleSelect(coord)


def test_select_identity() -> None:
    entity = _entity([SKODA, TESLA])
    assert entity.unique_id == "A-1_vehicle_choice"
    assert entity.name == "Vehicle Choice"
    assert entity.entity_category == "config"
    assert entity.icon == "mdi:car-multiple"


def test_select_shows_the_car_in_use() -> None:
    entity = _entity([TESLA, CHARGER, SKODA], chosen="T-3df0")
    assert entity.options == [AUTOMATIC, "Skoda Enyaq", "Tesla Model 3"]
    assert entity.current_option == "Tesla Model 3"
    assert entity.extra_state_attributes == {
        "vehicle_ids": {"Tesla Model 3": "T-3df0", "Skoda Enyaq": "S-409a"},
        "following": "Tesla Model 3",
        "chosen": True,
    }


@pytest.mark.parametrize("chosen", [None, "GONE"])
def test_automatic_unless_a_listed_car_is_pinned(chosen) -> None:
    entity = _entity([SKODA, TESLA], chosen=chosen)
    assert entity.current_option == AUTOMATIC
    assert entity.extra_state_attributes["following"] == "Skoda Enyaq"
    assert entity.extra_state_attributes["chosen"] is False


async def test_selecting_automatic_drops_the_choice() -> None:
    entity = _entity([SKODA, TESLA], chosen="T-3df0")
    await entity.async_select_option(AUTOMATIC)
    entity.coordinator.async_follow_automatically.assert_awaited_once_with()
    entity.coordinator.async_choose_vehicle.assert_not_awaited()


def test_a_car_named_like_automatic_is_told_apart() -> None:
    cars = [_car("AAAA1111", AUTOMATIC), _car("BBBB2222", "Tesla")]
    assert vehicle_options(cars) == {
        "Automatic (1111)": "AAAA1111",
        "Tesla": "BBBB2222",
    }


def test_select_without_a_car() -> None:
    entity = _entity([CHARGER])
    assert entity.options == []
    assert entity.current_option is None


async def test_selecting_a_car_chooses_it() -> None:
    entity = _entity([SKODA, TESLA])
    await entity.async_select_option("Tesla Model 3")
    entity.coordinator.async_choose_vehicle.assert_awaited_once_with("T-3df0")


async def test_selecting_an_unknown_car_changes_nothing() -> None:
    entity = _entity([SKODA, TESLA])
    with pytest.raises(
        ServiceValidationError, match=r"^No car called 'Nope'; nothing changed$"
    ):
        await entity.async_select_option("Nope")
    entity.coordinator.async_choose_vehicle.assert_not_awaited()


@pytest.mark.parametrize(("has_ev", "added"), [(True, 1), (False, 0)])
async def test_select_is_only_set_up_with_a_car(hass, has_ev, added) -> None:
    coord = SimpleNamespace(
        has_ev=has_ev, account_number="A-1", device_info={}, data={}
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(ev=coord, offered=set()))
    add = MagicMock()
    await select_mod.async_setup_entry(hass, entry, add)
    assert add.call_count == added
    if added:
        assert isinstance(add.call_args.args[0][0], EonNextEVVehicleSelect)
        # Offered, so its device can't be deleted while it's in use
        assert entry.runtime_data.offered == {"A-1_vehicle_choice"}
    else:
        assert entry.runtime_data.offered == set()


async def test_a_rate_limited_fetch_after_a_switch_keeps_no_old_sessions(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    history.data = {
        "sessions": [{"start": "skoda"}],
        "completed": {"total_kwh": 3.0, "slots": []},
    }
    coord.data = {"devices": [TESLA, SKODA]}
    with patch.object(history, "async_request_refresh", AsyncMock()):
        history.follow_car()
        await hass.async_block_till_done()
    history._note_good_poll()
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(side_effect=UpdateFailed(coord_mod.RATE_LIMIT_ERROR)),
    ):
        kept = await history._async_update_data()
    assert kept == {"sessions": [], "completed": {"total_kwh": 3.0, "slots": []}}


async def test_a_poll_overtaken_by_a_choice_keeps_what_is_shown(make_coord) -> None:
    # The poll found the Skoda; while its dispatches were fetched, the Tesla
    # was chosen and shown. The Skoda's answer mustn't replace it.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    shown = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.data = shown

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            coord.chosen_vehicle_id = "T-3df0"
            coord._choice = object()  # as async_choose_vehicle does
            return {"flexPlannedDispatches": DISPATCHES[:1]}
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(coord, "_sync_device_info") as sync,
    ):
        assert await coord._async_fetch() is shown
    sync.assert_not_called()


async def test_pinning_the_car_shown_keeps_its_plan(make_coord) -> None:
    # Pinning E.ON's first car, which already has smart charging, changes
    # nothing shown: its plan stays
    coord = make_coord()
    tesla = _status(TESLA, True)
    shown = {"devices": [SKODA, tesla], "flexPlannedDispatches": DISPATCHES[:1]}
    coord.data = shown
    coord._announced_plan, coord._plan_emptied = [{"start": "a"}], True
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, tesla)),
        patch.object(coord, "async_set_updated_data") as publish,
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
    ):
        await coord.async_choose_vehicle("S-409a")
    publish.assert_not_called()
    refresh.assert_awaited_once_with()
    assert coord.data is shown
    assert coord._announced_plan == [{"start": "a"}]
    assert coord._plan_emptied is True
    assert coord._entry.data[CONF_VEHICLE_ID] == "S-409a"


async def test_dispatches_are_checked_against_the_car_asked_for(make_coord) -> None:
    # An overlapping poll stored the Tesla's ID while this poll's combined
    # request was out for the Skoda: its dispatches are the Skoda's, so the
    # Tesla's are fetched rather than taking these as the Tesla's
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    coord.device_id = "S-409a"
    skoda_plan = [{"start": "s", "end": "e", "type": "SMART"}]

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            assert variables == {"deviceId": "T-3df0"}
            return {"flexPlannedDispatches": DISPATCHES[:1]}
        assert variables["deviceId"] == "S-409a"
        coord.device_id = "T-3df0"
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": skoda_plan}

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        data = await coord._async_fetch()
    assert data["flexPlannedDispatches"] == DISPATCHES[:1]


async def test_choosing_another_car_stores_its_id(make_coord) -> None:
    # Waiting for a plan after a write compares the car written to with the
    # stored ID, so it must be the chosen car even if the refresh fails
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    coord.device_id = "S-409a"
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.device_id == "T-3df0"
    assert coord._entry.data[CONF_DEVICE_ID] == "T-3df0"


async def test_an_overtaken_poll_leaves_the_stored_id(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA]}
    coord.device_id = None

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            coord.chosen_vehicle_id = "T-3df0"
            coord._choice = object()  # as async_choose_vehicle does
            coord.device_id = "T-3df0"
            return {"flexPlannedDispatches": []}
        return {"devices": [SKODA, TESLA]}

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        await coord._async_fetch()
    assert coord.device_id == "T-3df0"


def test_options_keep_their_order_whichever_car_is_in_use() -> None:
    # The car in use is listed first by the coordinator; select_next and
    # select_first need the same order every time
    kia = _ev("K-0001")
    kia["name"] = "Kia EV6"
    orders = [[TESLA, SKODA, kia], [SKODA, kia, TESLA], [kia, TESLA, SKODA]]
    assert {tuple(_entity(cars).options) for cars in orders} == {
        (AUTOMATIC, "Kia EV6", "Skoda Enyaq", "Tesla Model 3")
    }


# ── Handing smart charging to the chosen car ────────────────────────────────


def _status(car, suspended):
    return {**car, "status": {**car["status"], "isSuspended": suspended}}


async def _choose(coord, vehicle_id, *listed):
    with (
        patch.object(coord, "async_graphql_query", _listed(*listed)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle(vehicle_id)


async def test_every_cars_state_read_for_the_choice_is_shown(make_coord) -> None:
    # Nothing is sent to E.ON, but each car is shown as E.ON reported it just
    # now: the Tesla was paused in the app since the last poll
    coord = make_coord()
    coord.data = {"devices": [_status(TESLA, False), CHARGER, _status(SKODA, False)]}
    await _choose(coord, "S-409a", _status(TESLA, True), _status(SKODA, True))
    shown = {
        d["id"]: d["status"]["isSuspended"]
        for d in coord.data["devices"]
        if d["deviceType"] == "ELECTRIC_VEHICLES"
    }
    assert shown == {"S-409a": True, "T-3df0": True}
    assert coord.data["devices"][0]["id"] == "S-409a"
    assert coord.data["devices"][2] is CHARGER


async def test_only_the_chosen_cars_preferences_are_taken_from_the_read(
    make_coord,
) -> None:
    coord = make_coord()
    tesla = {**TESLA, "preferences": {"schedules": _week()}}
    coord.data = {"devices": [tesla, SKODA]}
    skoda_now = {**SKODA, "preferences": {"schedules": _week(soc=90)}}
    await _choose(coord, "S-409a", {**TESLA, "preferences": None}, skoda_now)
    by_id = {d["id"]: d for d in coord.data["devices"]}
    assert by_id["S-409a"]["preferences"] == skoda_now["preferences"]
    assert by_id["T-3df0"]["preferences"] == tesla["preferences"]


async def test_the_chosen_cars_state_read_just_now_is_shown(make_coord) -> None:
    # What's held says the Skoda is suspended; E.ON says just now it isn't
    coord = make_coord()
    held = {"devices": [_status(TESLA, True), _status(SKODA, True)]}
    coord.data = held
    await _choose(coord, "S-409a", _status(SKODA, False), _status(TESLA, True))
    assert coord.data is not held
    assert coord.data["devices"][0]["status"]["isSuspended"] is False


async def test_pinning_the_car_shown_keeps_what_is_held(make_coord) -> None:
    # Nothing held changes, so a change made in the app since the last poll
    # is still noticed by the next one; the select is told about the pin
    coord = make_coord()
    held = {"devices": [_status(SKODA, False), _status(TESLA, True)]}
    coord.data = held
    with patch.object(coord, "async_update_listeners") as told:
        await _choose(coord, "S-409a", _status(SKODA, False), _status(TESLA, True))
    told.assert_called_once_with()
    assert coord.data is held
    assert coord.chosen_vehicle_id == "S-409a"


async def test_pinning_the_car_shown_takes_each_cars_state_read_just_now(
    make_coord,
) -> None:
    # The Skoda was paused, and its target changed, in the app since the last
    # poll: its switch and its settings show that at once
    coord = make_coord()
    skoda = {**_status(SKODA, False), "preferences": {"schedules": _week()}}
    coord.data = {"devices": [skoda, _status(TESLA, False), CHARGER]}
    skoda_now = {**_status(SKODA, True), "preferences": {"schedules": _week(soc=90)}}
    await _choose(coord, "S-409a", skoda_now, _status(TESLA, False))
    by_id = {d["id"]: d for d in coord.data["devices"]}
    assert by_id["S-409a"]["status"]["isSuspended"] is True
    assert by_id["S-409a"]["preferences"] == skoda_now["preferences"]
    assert by_id["T-3df0"]["status"]["isSuspended"] is False
    assert coord.data["devices"][0]["id"] == "S-409a"
    assert coord.data["registeredKrakenflexDevice"] is not None


def test_states_arent_added_to_data_without_devices() -> None:
    data = {"devices": []}
    assert coord_mod._with_states(data, {"S-409a": {}}) is data


async def test_a_state_e_on_didnt_report_leaves_the_held_one(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [_status(TESLA, True), _status(SKODA, False)]}
    await _choose(coord, "S-409a", {**SKODA, "status": None}, _status(TESLA, True))
    assert coord.data["devices"][0]["id"] == "S-409a"
    assert coord.data["devices"][0]["status"]["isSuspended"] is False


async def test_a_failed_poll_overtaken_by_a_choice_keeps_what_is_shown(
    make_coord,
) -> None:
    # The poll went out for the Skoda; the Tesla was chosen and shown while it
    # was out, then the poll failed. What the choice showed stays, available.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    shown = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.data = shown

    async def fail(*_):
        coord._choice = coord._refreshed_choice = object()  # a choice made
        raise UpdateFailed("Cannot connect to E.ON Next")

    with patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)):
        assert await coord._async_update_data() is shown
    assert coord._good_at is None  # not counted as a good poll


async def test_a_failed_overtaken_poll_leaves_a_failed_refresh_failed(
    make_coord,
) -> None:
    # The choice's own refresh failed first: the overtaken poll failing too
    # mustn't mark the entities available again.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.last_update_success = False

    async def fail(*_):
        coord._choice = object()
        raise UpdateFailed("Cannot connect to E.ON Next")

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_failed_poll_overtaken_by_a_failed_hand_over_still_fails(
    make_coord,
) -> None:
    # A failed hand-over replaces the choice token but no refresh follows it,
    # so the poll's failure is judged as any other.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}

    async def fail(*_):
        coord._choice = object()  # as a failed hand-over does
        raise UpdateFailed("Cannot connect to E.ON Next")

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_rate_limited_overtaken_poll_leaves_a_failed_refresh_failed(
    make_coord,
) -> None:
    # Within the rate-limit ride-out window, but the choice's refresh failed
    # already: the failure stands.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord._note_good_poll()
    coord.last_update_success = False

    async def fail(*_):
        coord._choice = coord._refreshed_choice = object()
        raise UpdateFailed(coord_mod.RATE_LIMIT_ERROR)

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_rate_limited_poll_not_overtaken_is_still_ridden_out(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    held = {"devices": [TESLA], "flexPlannedDispatches": []}
    coord.data = held
    coord._note_good_poll()
    with patch.object(
        coord,
        "_async_fetch",
        AsyncMock(side_effect=UpdateFailed(coord_mod.RATE_LIMIT_ERROR)),
    ):
        assert await coord._async_update_data() is held


async def test_a_pin_dropped_by_a_poll_doesnt_count_as_refreshed(
    make_coord,
) -> None:
    # Only a choice made with the select is followed by a refresh
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    coord._forget_choice()
    assert coord._refreshed_choice is not coord._choice
    await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert coord._refreshed_choice is coord._choice


async def test_dropping_a_choice_counts_as_refreshed(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    with patch.object(coord, "async_refresh", AsyncMock()):
        await coord.async_follow_automatically()
    assert coord._refreshed_choice is coord._choice


async def test_a_failed_poll_not_overtaken_still_fails(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA], "flexPlannedDispatches": []}
    with (
        patch.object(
            coord,
            "_async_fetch",
            AsyncMock(side_effect=UpdateFailed("Cannot connect to E.ON Next")),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_failed_overtaken_poll_before_any_data_still_fails(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = None

    async def fail(*_):
        coord._choice = object()
        raise UpdateFailed("Cannot connect to E.ON Next")

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_an_overtaken_answer_leaves_a_failed_refresh_failed(
    make_coord,
) -> None:
    # The choice's refresh failed before this older poll answered: the older
    # answer is dropped and the failure stands.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.last_update_success = False

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            coord._choice = coord._refreshed_choice = object()
            return {"flexPlannedDispatches": DISPATCHES[:1]}
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_poll_from_before_choosing_the_same_car_again_is_dropped(
    make_coord,
) -> None:
    # The Skoda is already pinned. A poll goes out, then the Skoda is chosen
    # again. The poll's answer still counts as from before the choice.
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    coord.data = {"devices": [_status(SKODA, True), _status(TESLA, True)]}
    choice_made = asyncio.Event()
    stale = {"devices": [_status(SKODA, True), _status(TESLA, True)]}

    async def answer(query, variables):
        if query == QUERY_DEVICE_PREFERENCES:
            return {"devices": [_status(SKODA, True), _status(TESLA, True)]}
        await choice_made.wait()
        return {**stale, "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        poll = asyncio.create_task(coord._async_fetch())
        await asyncio.sleep(0)
        await coord.async_choose_vehicle("S-409a")
        shown = coord.data
        choice_made.set()
        assert await poll is shown


async def test_every_choice_overtakes_polls_sent_before_it(make_coord) -> None:
    coord = make_coord()
    seen = []
    for _ in range(3):
        await _choose(coord, "S-409a", _status(SKODA, False), _status(TESLA, True))
        seen.append(coord._choice)
    assert len({id(c) for c in seen}) == 3


async def test_a_car_e_on_doesnt_list_overtakes_no_poll(make_coord) -> None:
    coord = make_coord()
    before = coord._choice
    with pytest.raises(ServiceValidationError):
        await _choose(coord, "GONE", _status(TESLA, False), _status(SKODA, True))
    assert coord._choice is before


async def test_an_overtaken_poll_finding_no_car_keeps_the_chosen_id(
    make_coord,
) -> None:
    # A poll out before the choice comes back "no device": it's dropped, and
    # mustn't clear the ID the choice stored
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [_status(TESLA, False), _status(SKODA, True)]}
    asked, choice_made = asyncio.Event(), asyncio.Event()

    async def query_ev(with_dispatches, variables):
        asked.set()
        await choice_made.wait()
        raise UpdateFailed(f"GraphQL errors: {coord_mod.NO_DEVICE_ERROR}")

    with patch.object(coord, "_async_query_ev", side_effect=query_ev):
        coord.device_id = None
        poll = asyncio.create_task(coord._async_fetch())
        await asked.wait()
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
        assert coord.device_id == "S-409a"
        shown = coord.data
        choice_made.set()
        assert await poll is shown
    assert coord.device_id == "S-409a"


# ── Automatic ───────────────────────────────────────────────────────────────


def _state(car, state):
    return {**car, "status": {**car["status"], "currentState": state}}


IN_PROGRESS, OFF_CABLE = "SMART_CONTROL_IN_PROGRESS", "SMART_CONTROL_NOT_AVAILABLE"


@pytest.mark.parametrize(
    ("devices", "chosen", "shown", "expected"),
    [
        # A pinned car E.ON lists wins over the car it can smart charge
        ([TESLA, _state(SKODA, IN_PROGRESS)], "T-3df0", None, "T-3df0"),
        # Automatic: the one car E.ON can smart charge now
        ([TESLA, _state(SKODA, IN_PROGRESS)], None, "T-3df0", "S-409a"),
        ([TESLA, _state(SKODA, "BOOSTING")], None, None, "S-409a"),
        # A pinned car E.ON no longer lists is Automatic too
        ([TESLA, _state(SKODA, IN_PROGRESS)], "GONE", "T-3df0", "S-409a"),
        # None it is managing, or more than one: stay on the car shown.
        # Capable (could be controlled) isn't managed
        (
            [_state(TESLA, OFF_CABLE), _state(SKODA, OFF_CABLE)],
            None,
            "S-409a",
            "S-409a",
        ),
        ([TESLA, SKODA], None, "S-409a", "S-409a"),
        # The car shown is off the cable, the other plugged in and ready
        ([_state(TESLA, OFF_CABLE), SKODA], None, "T-3df0", "S-409a"),
        (
            [_state(TESLA, IN_PROGRESS), _state(SKODA, "BOOSTING")],
            None,
            "S-409a",
            "S-409a",
        ),
        ([_state(TESLA, OFF_CABLE), _state(SKODA, IN_PROGRESS)], None, None, "S-409a"),
        # No status, and a charger in a managed state, don't count
        (
            [{**TESLA, "status": None}, _state(SKODA, IN_PROGRESS)],
            None,
            "T-3df0",
            "S-409a",
        ),
        ([{**CHARGER, "status": {"currentState": IN_PROGRESS}}], None, None, None),
        ([], "T-3df0", "S-409a", "S-409a"),
    ],
)
def test_car_to_follow(devices, chosen, shown, expected) -> None:
    assert coord_mod._car_to_follow({"devices": devices}, chosen, shown) == expected


def test_car_to_follow_without_devices() -> None:
    assert coord_mod._car_to_follow({}, None, "S-409a") == "S-409a"


async def test_automatic_follows_the_car_e_on_is_smart_charging(make_coord) -> None:
    # E.ON lists the Tesla first, but it's the Skoda it is charging
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    skoda = _state(SKODA, IN_PROGRESS)
    q = AsyncMock(
        side_effect=[
            {"devices": [TESLA, skoda], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": DISPATCHES[:1]},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert [d["id"] for d in out["devices"]] == ["S-409a", "T-3df0"]
    assert q.await_args_list[1].args == (QUERY_DISPATCHES, {"deviceId": "S-409a"})
    assert out["flexPlannedDispatches"] == DISPATCHES[:1]
    assert coord.device_id == "S-409a"


async def test_automatic_stays_on_the_car_shown_once_unplugged(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_DEVICE_ID: "S-409a"}
    )
    both = [_state(TESLA, OFF_CABLE), _state(SKODA, OFF_CABLE)]
    q = AsyncMock(return_value={"devices": both, "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert out["devices"][0]["id"] == "S-409a"
    q.assert_awaited_once()  # the combined request was for the car kept
    assert coord.device_id == "S-409a"


async def test_automatic_writes_go_to_the_car_shown(make_coord) -> None:
    # The preferences answer has no smart-control states: E.ON listing the
    # Tesla first mustn't send the Skoda's settings to it
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, TESLA]})

    def both(soc):
        tesla = _held(_week(), "T-3df0")["devices"]
        skoda = _held(_week(soc=soc), "S-409a")["devices"]
        return {"devices": tesla + skoda}

    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[both(100), both(85)])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "S-409a"
    assert result["vehicle_id"] == "S-409a"


async def test_following_automatically_drops_the_choice(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    choice = coord._choice

    async def poll():
        # Stored before the refresh, which doesn't hold up writes
        assert coord.chosen_vehicle_id is None
        assert CONF_VEHICLE_ID not in coord._entry.data
        assert not coord._prefs_lock.locked()

    with (
        patch.object(coord, "async_graphql_query", AsyncMock()) as query,
        patch.object(coord, "async_refresh", AsyncMock(side_effect=poll)) as refresh,
    ):
        await coord.async_follow_automatically()
    refresh.assert_awaited_once_with()
    query.assert_not_awaited()  # nothing is read or sent to E.ON
    assert coord._choice is not choice  # polls sent before it are overtaken
    assert coord._entry.data[CONF_DEVICE_ID] == BASE_DATA[CONF_DEVICE_ID]


async def test_following_automatically_again_changes_nothing(make_coord) -> None:
    coord = make_coord()
    choice, data = coord._choice, coord._entry.data
    with patch.object(coord, "async_refresh", AsyncMock()) as refresh:
        await coord.async_follow_automatically()
    refresh.assert_not_awaited()
    assert coord._choice is choice
    assert coord._entry.data is data


async def test_following_automatically_waits_for_a_write_under_way(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    with patch.object(coord, "async_refresh", AsyncMock()):
        async with coord._prefs_lock:
            task = asyncio.ensure_future(coord.async_follow_automatically())
            await asyncio.sleep(0)
            assert coord.chosen_vehicle_id == "T-3df0"
        await task
    assert coord.chosen_vehicle_id is None


async def test_a_pinned_car_e_on_no_longer_lists_is_forgotten(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "GONE"}
    )
    q = AsyncMock(
        side_effect=[
            {"devices": [TESLA, SKODA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    # Back to Automatic for good: it isn't pinned again if E.ON lists it again
    assert coord.chosen_vehicle_id is None
    assert CONF_VEHICLE_ID not in coord._entry.data


@pytest.mark.parametrize("devices", [[], [CHARGER]])
async def test_a_pin_is_kept_through_an_answer_with_no_car(make_coord, devices) -> None:
    # E.ON briefly lists no car while it switches car
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    q = AsyncMock(return_value={"devices": devices, "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert coord.chosen_vehicle_id == "T-3df0"
    assert coord._entry.data[CONF_VEHICLE_ID] == "T-3df0"


async def test_a_listed_pin_is_kept(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    q = AsyncMock(
        side_effect=[
            {"devices": [SKODA, TESLA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert coord.chosen_vehicle_id == "T-3df0"


async def test_a_read_for_a_car_stays_on_it_while_listed(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    listed = {"devices": [SKODA, TESLA]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=listed)):
        stays = await coord._async_read_preferences("T-3df0")
        gone = await coord._async_read_preferences("GONE")
        followed = await coord._async_read_preferences()
    assert stays["devices"][0]["id"] == "T-3df0"
    assert gone["devices"][0]["id"] == "S-409a"  # the car followed
    assert followed["devices"][0]["id"] == "S-409a"


def _two_cars_held(make_coord, socs, moves_to=None):
    """A coordinator on Automatic showing the Skoda, and a fake E.ON holding
    each car's target (socs), listing the Tesla first. After the first write,
    Automatic moves to moves_to, as a poll finding E.ON managing it would.
    """
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, TESLA]})
    sent = []

    async def query(q, variables=None):
        assert q == QUERY_DEVICE_PREFERENCES
        return {
            "devices": [
                *_held(_week(soc=socs["T-3df0"]), "T-3df0")["devices"],
                *_held(_week(soc=socs["S-409a"]), "S-409a")["devices"],
            ]
        }

    async def mutate(_q, variables):
        car = variables["input"]["deviceId"]
        socs[car] = variables["input"]["schedules"][0]["max"]
        sent.append((car, socs[car]))
        if moves_to:
            coord.device_id = moves_to

    patches = (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=query)),
        patch.object(coord, "async_graphql_mutation", AsyncMock(side_effect=mutate)),
        patch.object(coord, "async_request_refresh", AsyncMock()),
    )
    return coord, sent, patches


async def test_a_replan_stays_on_its_car_when_automatic_moves(make_coord) -> None:
    socs = {"T-3df0": 60, "S-409a": 100}
    coord, sent, (p1, p2, p3) = _two_cars_held(make_coord, socs, moves_to="T-3df0")
    with p1, p2, p3:
        result = await coord.async_replan()
    # The nudge and the restore both went to the Skoda; the Tesla is untouched
    assert sent == [("S-409a", 95), ("S-409a", 100)]
    assert socs == {"T-3df0": 60, "S-409a": 100}
    assert result["vehicle_id"] == "S-409a"


async def test_a_write_is_confirmed_on_its_car_when_automatic_moves(
    make_coord,
) -> None:
    socs = {"T-3df0": 60, "S-409a": 100}
    coord, sent, (p1, p2, p3) = _two_cars_held(make_coord, socs, moves_to="T-3df0")
    with p1, p2, p3:
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert sent == [("S-409a", 85)]
    assert result["vehicle_id"] == "S-409a"


async def test_a_choice_missing_from_a_newer_poll_is_shown_as_e_on_listed_it(
    make_coord,
) -> None:
    # A poll landed during the choice without the Tesla: show the Tesla as
    # E.ON listed it for the choice, never the Skoda's settings under its ID
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, CHARGER]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert [d["id"] for d in coord.data["devices"]] == ["T-3df0", "S-409a", "CP1"]
    assert coord.ev_device_id == "T-3df0"


async def test_a_pinned_cars_change_isnt_sent_once_e_on_drops_it(make_coord) -> None:
    # E.ON stopped listing the pinned Tesla after the last poll
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(
            ServiceValidationError,
            match=r"^E\.ON Next no longer lists the chosen car T-3df0, so nothing "
            r"was changed\. Choose a car \(or Automatic\) in Vehicle Choice$",
        ),
    ):
        await coord.async_set_charge_preferences(target_soc=85)
    mutate.assert_not_awaited()


async def test_automatic_keeps_its_car_through_an_answer_with_no_car(
    make_coord,
) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_DEVICE_ID: "S-409a"}
    )
    q = AsyncMock(
        side_effect=[
            # E.ON briefly lists no car: the stored ID is cleared
            {"devices": [], "flexPlannedDispatches": []},
            # Then both, neither being charged: still the Skoda, not E.ON's first
            {"devices": [TESLA, SKODA]},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
        assert coord.device_id is None
        out = await coord._async_update_data()
    assert out["devices"][0]["id"] == "S-409a"
    assert coord.device_id == "S-409a"


async def test_dropping_a_pin_overtakes_polls_sent_before_it(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "GONE"}
    )
    choice = coord._choice
    q = AsyncMock(
        side_effect=[
            {"devices": [TESLA, SKODA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert coord._choice is not choice


async def test_a_pin_dropped_while_a_write_reads_still_refuses_it(make_coord) -> None:
    # A poll drops the pin while the write's read is out, and E.ON lists only
    # the Skoda: the Tesla's change mustn't go to the Skoda
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})

    async def query(*_):
        coord._forget_choice()
        return {"devices": [SKODA]}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=query)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError, match="no longer lists the chosen car"),
    ):
        await coord.async_set_charge_preferences(target_soc=85)
    mutate.assert_not_awaited()


async def test_a_chosen_car_is_shown_with_its_settings_read_just_now(
    make_coord,
) -> None:
    coord = make_coord()
    old = _held(_week(soc=100), "T-3df0")["devices"][0]
    new = _held(_week(soc=80), "T-3df0")["devices"][0]
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, old]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, new)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    shown = coord.data["devices"][0]
    assert shown["id"] == "T-3df0"
    assert shown["preferences"] == new["preferences"]


async def test_a_chosen_car_is_shown_with_its_state_read_just_now(
    make_coord,
) -> None:
    # Held from the last poll as off the cable; read just now, E.ON is smart
    # charging it. Fields only a full poll reads are kept.
    coord = make_coord()
    old = {**TESLA, "status": {**TESLA["status"], "currentState": OFF_CABLE, "x": 1}}
    new = _state(TESLA, IN_PROGRESS)
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, old]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, new)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    status = coord.data["devices"][0]["status"]
    assert status["currentState"] == IN_PROGRESS
    assert status["x"] == 1


def test_the_preferences_read_asks_for_each_cars_state() -> None:
    assert "status { isSuspended currentState }" in QUERY_DEVICE_PREFERENCES


async def test_automatic_writes_go_to_a_car_e_on_took_on_since_the_poll(
    make_coord,
) -> None:
    # Shown: the Skoda. Since the last poll E.ON has started charging the Tesla
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, TESLA]})

    def both(soc):
        skoda = _held(_week(), "S-409a")["devices"][0]
        tesla = _held(_week(soc=soc), "T-3df0")["devices"][0]
        tesla["status"] = {"isSuspended": False, "currentState": IN_PROGRESS}
        return {"devices": [skoda, tesla]}

    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[both(100), both(85)])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "T-3df0"
    assert result["vehicle_id"] == "T-3df0"
    # A check for the car shown is refused: E.ON is on the other car now
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=both(85))),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError),
    ):
        await coord.async_set_charge_preferences(
            target_soc=80, expected_vehicle_id="S-409a"
        )
    mutate.assert_not_awaited()


async def test_every_forgotten_pin_overtakes_polls_sent_before_it(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord._forget_choice()
    between = coord._choice  # a poll sent between two drops of the pin
    coord.chosen_vehicle_id = "S-409a"
    coord._forget_choice()
    assert coord._choice is not between


async def test_forgetting_a_pin_the_entry_doesnt_hold_is_fine(make_coord) -> None:
    coord = make_coord()
    coord.chosen_vehicle_id = "T-3df0"  # held, though not stored
    coord._forget_choice()
    assert coord.chosen_vehicle_id is None
    assert CONF_VEHICLE_ID not in coord._entry.data


async def test_a_chosen_car_already_held_keeps_what_the_poll_had(make_coord) -> None:
    # The preferences read lists fewer fields than a poll: a car already held
    # keeps the poll's (make, model, alerts) and takes the fresh preferences
    coord = make_coord()
    polled = {**TESLA, "make": "Tesla", "model": "Model 3"}
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, polled]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    shown = coord.data["devices"][0]
    assert (shown["id"], shown["make"], shown["model"]) == (
        "T-3df0",
        "Tesla",
        "Model 3",
    )


async def test_history_with_no_car_shown_is_the_pinned_car(hass, make_coord) -> None:
    # E.ON briefly listed no car, the Tesla is still pinned, and the history
    # lists only the Skoda: no sessions rather than the Skoda's
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = {"devices": []}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    only_skoda = {"devices": [_sessions("S-409a", "skoda")]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=only_skoda)):
        data = await history._async_update_data()
    assert data["sessions"] == []
    # And the pinned car's own sessions when the history lists it
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == ["tesla"]


# ── A choice while a poll reads another car's plan (#81's _async_fleet) ─────


async def _poll_held_in_fleet_read(coord, release_after):
    """Run a poll that waits in the other car's plan read while release_after runs.

    The poll starts with the Tesla shown; E.ON lists the Tesla first, so the
    Skoda's plan is read separately, and that read waits for the choice.
    """
    in_fleet, go_on = asyncio.Event(), asyncio.Event()

    async def answer(query, variables):
        if query == QUERY_DEVICE_PREFERENCES:
            return {"devices": [TESLA, SKODA]}
        if query == QUERY_DISPATCHES and variables["deviceId"] == "S-409a":
            in_fleet.set()
            await go_on.wait()
            return {"flexPlannedDispatches": []}
        return {"devices": [TESLA, SKODA], "flexPlannedDispatches": DISPATCHES[:1]}

    with (
        patch.object(coord_mod.EonNextEVCoordinator, "_async_fleet", REAL_FLEET),
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        poll = asyncio.create_task(coord._async_update_data())
        await in_fleet.wait()
        await release_after()
        go_on.set()
        return await poll


async def test_a_poll_reading_another_cars_plan_cant_undo_a_choice(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})
    coord.device_id = "T-3df0"

    async def choose_skoda():
        await coord.async_choose_vehicle("S-409a")

    out = await _poll_held_in_fleet_read(coord, choose_skoda)
    shown = coord.data
    # The poll's answer is from before the choice: what the choice showed stays
    assert out is shown
    assert shown["devices"][0]["id"] == "S-409a"
    assert coord.device_id == "S-409a"
    assert coord.chosen_vehicle_id == "S-409a"


async def test_a_poll_overtaken_by_a_choice_isnt_a_good_poll(make_coord) -> None:
    # Its answer was thrown away, so it mustn't stretch how long held data is
    # kept through a rate limit
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})
    coord.device_id = "T-3df0"

    async def choose_skoda():
        await coord.async_choose_vehicle("S-409a")

    with patch.object(coord, "_note_good_poll") as good:
        await _poll_held_in_fleet_read(coord, choose_skoda)
    good.assert_not_called()


async def test_a_poll_not_overtaken_is_a_good_poll(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})
    coord.device_id = "T-3df0"

    async def nothing():
        return None

    with patch.object(coord, "_note_good_poll") as good:
        out = await _poll_held_in_fleet_read(coord, nothing)
    good.assert_called_once_with()
    assert out["devices"][0]["id"] == "T-3df0"
    assert {c["id"] for c in out["ev_fleet"]} == {"T-3df0", "S-409a"}


async def test_the_chosen_car_shows_the_plan_held_for_it(make_coord) -> None:
    # #81 holds each car's plan: shown at once, not an empty plan that reads
    # as "nothing planned" until the refresh
    coord = make_coord()
    skoda_plan = [{"start": "s", "end": "e", "type": "SMART"}]
    coord.data = {
        "devices": [TESLA, SKODA],
        "flexPlannedDispatches": DISPATCHES[:1],
        "ev_fleet": [
            {"id": "T-3df0", "plan": DISPATCHES[:1]},
            {"id": "S-409a", "plan": skoda_plan},
        ],
    }
    coord._announced_plan, coord._plan_emptied = DISPATCHES[:1], True
    await _choose(coord, "S-409a", TESLA, SKODA)
    assert coord.data["flexPlannedDispatches"] == skoda_plan
    # The Tesla's plan history doesn't carry over to the Skoda
    assert (coord._announced_plan, coord._plan_emptied) == (None, False)
    assert coord.data["plannedDispatches"] != []


async def test_a_chosen_car_with_no_plan_held_shows_none(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": DISPATCHES[:1]}
    await _choose(coord, "S-409a", TESLA, SKODA)
    assert coord.data["flexPlannedDispatches"] == []


async def test_following_automatically_shows_at_once(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    with (
        patch.object(coord, "async_refresh", AsyncMock()),
        patch.object(coord, "async_update_listeners") as told,
    ):
        await coord.async_follow_automatically()
    told.assert_called_once_with()


async def test_a_pinned_car_must_be_listed_as_a_car(make_coord) -> None:
    # Another kind of device with the pinned car's ID doesn't count: nothing
    # is sent to whichever car E.ON lists instead
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    not_a_car = {**CHARGER, "id": "S-409a"}
    with (
        patch.object(coord, "async_graphql_query", _listed(TESLA, not_a_car)),
        pytest.raises(ServiceValidationError, match="no longer lists the chosen"),
    ):
        await coord._async_read_preferences()


# ── Controls only change the car shown ──────────────────────────────────────


def _managed(car, managing, soc=100):
    state = "SMART_CONTROL_IN_PROGRESS" if managing else "SMART_CONTROL_NOT_AVAILABLE"
    return {
        **car,
        "status": {"currentState": state, "isSuspended": False},
        "preferences": _held(_week(soc=soc), car["id"])["devices"][0]["preferences"],
    }


# The Tesla is on screen; E.ON has moved to the Skoda since the last poll
SHOWN = {"devices": [_managed(TESLA, True), _managed(SKODA, False)]}
MOVED = {"devices": [_managed(TESLA, False), _managed(SKODA, True)]}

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


async def _control(coord, name, answer):
    """Use a control while E.ON answers `answer`; the mutation and refresh mocks."""
    query = answer if isinstance(answer, AsyncMock) else AsyncMock(return_value=answer)
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        try:
            await CONTROLS[name](coord)
        except HomeAssistantError as err:
            return err, mutate, refresh
    return None, mutate, refresh


@pytest.mark.parametrize("name", CONTROLS)
async def test_a_control_doesnt_change_a_car_that_isnt_shown(make_coord, name) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    err, mutate, refresh = await _control(coord, name, MOVED)
    assert isinstance(err, coord_mod.OtherVehicleError)
    assert str(err) == (
        "E.ON Next is now on Skoda Enyaq, not Tesla Model 3, so nothing was "
        "changed. Check which car is shown, then try again"
    )
    assert err.found == "Skoda Enyaq"
    mutate.assert_not_awaited()
    refresh.assert_awaited_once_with()
    assert not coord.command_lock.locked()


@pytest.mark.parametrize("name", ["boost on", "boost off", "smart on", "smart off"])
async def test_a_switch_acts_on_the_car_shown(make_coord, name) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    err, mutate, refresh = await _control(coord, name, SHOWN)
    assert err is None
    assert mutate.await_args.args[1]["deviceId"] == "T-3df0"
    refresh.assert_awaited_once_with()


async def test_a_refused_boost_shows_e_ons_state_again(make_coord) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    switch = _quiet(EonNextEVBoostChargeSwitch(coord))
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=MOVED)),
        patch.object(coord, "async_request_refresh", AsyncMock()),
        pytest.raises(coord_mod.OtherVehicleError),
    ):
        await switch.async_turn_on()
    assert switch.is_on is False
    assert switch.assumed_state is False


@pytest.mark.parametrize("name", CONTROLS)
async def test_a_car_appearing_after_a_poll_with_none_isnt_changed(
    make_coord, name
) -> None:
    # The last poll found no car, so the last car followed is what counts
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "T-3df0"})
    coord.data = {"devices": []}
    coord.device_id = None
    err, mutate, refresh = await _control(coord, name, {"devices": [SKODA]})
    assert isinstance(err, coord_mod.OtherVehicleError)
    assert "Skoda Enyaq, not the car shown, so" in str(err)
    mutate.assert_not_awaited()
    refresh.assert_awaited_once_with()


async def test_a_choice_made_while_a_control_waits_stops_it(make_coord) -> None:
    # The target was set with the Tesla on screen; the Skoda is then pinned
    # before the write's turn comes
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=SHOWN)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        async with coord.command_lock:
            write = asyncio.create_task(coord.async_set_shown_preferences(85))
            await asyncio.sleep(0)
            coord.chosen_vehicle_id = "S-409a"
        with pytest.raises(coord_mod.OtherVehicleError):
            await write
    mutate.assert_not_awaited()


@pytest.mark.parametrize("name", CONTROLS)
async def test_a_dropped_pin_is_a_validation_error_on_every_control(
    make_coord, name
) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    err, mutate, refresh = await _control(coord, name, {"devices": [SKODA]})
    assert type(err) is ServiceValidationError
    assert str(err).startswith("E.ON Next no longer lists the chosen car T-3df0")
    mutate.assert_not_awaited()
    refresh.assert_awaited_once_with()


async def test_an_action_still_goes_to_the_car_e_on_moved_to(make_coord) -> None:
    # An action has no screen: it writes to the car E.ON is on and says which
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    after = {"devices": [_managed(TESLA, False), _managed(SKODA, True, soc=85)]}
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[MOVED, after])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "S-409a"
    assert result["vehicle_id"] == "S-409a"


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
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "A"})
    assert (await _wait_on(coord, "B", polled))["settled"] is True


@pytest.mark.parametrize("polled", [["C"], [None], ["B", "A"], ["B", "C"]])
async def test_a_switch_during_the_wait_is_still_reported(make_coord, polled) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "A"})
    with pytest.raises(HomeAssistantError, match="moved to another car"):
        await _wait_on(coord, "B", polled)


# ── Older installs: the device keeps its name ───────────────────────────────


@pytest.mark.parametrize(
    "registered, cars, expected",
    [
        ("Tesla Model 3", [SKODA, TESLA], "Tesla Model 3"),  # Automatic moved on
        ("Tesla Model 3", [SKODA], "Skoda Enyaq"),  # that car has gone
        (None, [SKODA, TESLA], "Skoda Enyaq"),  # not set up before
        (None, [_car("S-409a", None)], "E.ON Next EV"),
        (None, [_car("S-409a", "")], "E.ON Next EV"),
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


# ── A change made in the app just before choosing a car ─────────────────────


@pytest.mark.parametrize("chosen", ["T-3df0", "S-409a"])
async def test_an_app_change_found_by_a_choice_is_reported_once(
    hass, make_coord, chosen
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    now = {"devices": [_managed(TESLA, True, 90), _managed(SKODA, False, 80)]}
    await _choose(coord, chosen, *now["devices"])
    await hass.async_block_till_done()
    assert [(e.data["device_id"], e.data["target_charge"]) for e in seen] == [
        ("T-3df0", 90),
        ("S-409a", 80),
    ]
    assert {e.data["changed_by"] for e in seen} == {"outside_home_assistant"}
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={**now, "flexPlannedDispatches": []}),
    ):
        coord.data = await coord._async_update_data()
    await hass.async_block_till_done()
    assert len(seen) == 2


async def test_a_poll_during_a_choices_read_doesnt_report_the_change_too(
    hass, make_coord
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    now = {"devices": [_managed(TESLA, True, 90), _managed(SKODA, False)]}

    async def answer(query, _variables=None):
        if query == QUERY_DEVICE_PREFERENCES:
            # A whole poll comes and goes while the choice reads the cars
            coord.data = await coord._async_update_data()
        return {**now, "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("S-409a")
    await hass.async_block_till_done()
    assert [e.data["device_id"] for e in seen] == ["T-3df0"]
    assert coord._prefs_writing == 0


async def test_a_failed_choice_lets_polls_show_preferences_again(make_coord) -> None:
    coord = make_coord()
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=UpdateFailed("down"))
        ),
        pytest.raises(UpdateFailed),
    ):
        await coord.async_choose_vehicle("S-409a")
    assert coord._prefs_writing == 0


async def test_a_choice_with_no_schedules_read_keeps_those_shown(make_coord) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    await _choose(coord, "S-409a", TESLA, {**SKODA, "preferences": None})
    assert coord.data["devices"][0]["id"] == "S-409a"
    assert coord_mod._schedules_of(coord.data["devices"][0]) == _week()


@pytest.mark.parametrize("name", CONTROLS)
async def test_a_control_with_no_car_linked_refreshes(make_coord, name) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    err, mutate, refresh = await _control(coord, name, {"devices": []})
    assert isinstance(err, coord_mod.OtherVehicleError)
    assert str(err).startswith("E.ON Next has no car linked, so nothing was changed.")
    assert err.found is None
    mutate.assert_not_awaited()
    refresh.assert_awaited_once_with()


async def test_a_replan_sends_nothing_if_e_on_moves_before_the_nudge(
    make_coord,
) -> None:
    # On the Tesla when read for the replan, on the Skoda just before the nudge
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(SHOWN)
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[SHOWN, MOVED])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError, match="nothing was changed"),
    ):
        await coord.async_replan("T-3df0")
    mutate.assert_not_awaited()


def test_a_managed_car_without_an_id_isnt_followed() -> None:
    nameless = {**_managed(SKODA, True), "id": None}
    data = {"devices": [nameless, _managed(TESLA, False)]}
    assert coord_mod._car_to_follow(data, None, "T-3df0") == "T-3df0"


async def test_dropping_a_pinned_car_is_logged(make_coord, caplog) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "GONE"}
    )
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={"devices": [SKODA], "flexPlannedDispatches": []}),
    ):
        await coord._async_update_data()
    assert coord.chosen_vehicle_id is None
    assert (
        "E.ON Next no longer lists the car chosen in Vehicle Choice, so it's back "
        "on Automatic"
    ) in caplog.messages


async def test_a_poll_with_no_car_keeps_the_sessions(hass, make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    history.data = held = {"sessions": [{"start": "skoda"}], "completed": {}}
    with patch.object(history, "async_request_refresh", AsyncMock()) as refresh:
        coord.data = {"devices": []}
        history.follow_car()
        coord.data = {"devices": [SKODA, TESLA]}
        history.follow_car()
        await hass.async_block_till_done()
        assert history.data is held
        refresh.assert_not_awaited()
        # Another car after the gap is still a change of car
        coord.data = {"devices": []}
        history.follow_car()
        coord.data = {"devices": [TESLA, SKODA]}
        history.follow_car()
        await hass.async_block_till_done()
        assert history.data["sessions"] == []
        refresh.assert_awaited_once_with()


async def test_history_fetched_with_no_car_shown_is_the_last_cars(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    coord.data = {"devices": []}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == ["skoda"]


NAMELESS = {"name": "Unknown", "deviceType": "ELECTRIC_VEHICLES", "id": None}


@pytest.mark.parametrize("shown", [None, "GONE"])
def test_a_car_without_an_id_listed_first_is_passed_over(shown) -> None:
    data = {"devices": [NAMELESS, _managed(SKODA, False), _managed(TESLA, False)]}
    assert coord_mod._car_to_follow(data, None, shown) == "S-409a"


async def test_a_pin_is_kept_when_the_only_car_listed_has_no_id(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={"devices": [NAMELESS], "flexPlannedDispatches": []}),
    ):
        await coord._async_update_data()
    assert coord.chosen_vehicle_id == "T-3df0"


async def test_history_not_used_isnt_a_good_poll(hass, make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)

    async def answer(*_):
        coord.data = {"devices": [TESLA, SKODA]}
        return HISTORY

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(history, "_note_good_poll") as good,
    ):
        await history._async_update_data()
        good.assert_not_called()
        await history._async_update_data()
        good.assert_called_once_with()


def _in(car, state):
    return {**car, "status": {"currentState": state}}


@pytest.mark.parametrize(
    "tesla, skoda, others, expected",
    [
        # The Tesla (shown) is unplugged and the Skoda plugged in, not planned
        ("SMART_CONTROL_NOT_AVAILABLE", "SMART_CONTROL_CAPABLE", [], "S-409a"),
        # Neither is plugged in
        ("SMART_CONTROL_NOT_AVAILABLE", "SMART_CONTROL_NOT_AVAILABLE", [], "T-3df0"),
        # Both are, or the Tesla's state doesn't say it's away
        ("SMART_CONTROL_CAPABLE", "SMART_CONTROL_CAPABLE", [], "T-3df0"),
        ("LOST_CONNECTION", "SMART_CONTROL_CAPABLE", [], "T-3df0"),
        (None, "SMART_CONTROL_CAPABLE", [], "T-3df0"),
        ("SMART_CONTROL_NOT_AVAILABLE", "LOST_CONNECTION", [], "T-3df0"),
        # Two other cars are ready: no telling which
        (
            "SMART_CONTROL_NOT_AVAILABLE",
            "SMART_CONTROL_CAPABLE",
            [_in(_car("K-0001", "Kia"), "SMART_CONTROL_CAPABLE")],
            "T-3df0",
        ),
        # Another car E.ON is managing comes first, whichever is ready
        (
            "SMART_CONTROL_NOT_AVAILABLE",
            "SMART_CONTROL_CAPABLE",
            [_in(_car("K-0001", "Kia"), "BOOSTING")],
            "K-0001",
        ),
        # Several managed: no telling which, so not the one that's only ready
        (
            "SMART_CONTROL_NOT_AVAILABLE",
            "SMART_CONTROL_CAPABLE",
            [
                _in(_car("K-0001", "Kia"), "BOOSTING"),
                _in(_car("V-0002", "Volvo"), "SMART_CONTROL_IN_PROGRESS"),
            ],
            "T-3df0",
        ),
    ],
)
def test_automatic_moves_to_the_car_plugged_in_once_the_other_has_gone(
    tesla, skoda, others, expected
) -> None:
    data = {"devices": [_in(TESLA, tesla), _in(SKODA, skoda), *others]}
    assert coord_mod._car_to_follow(data, None, "T-3df0") == expected
    # A pinned car is followed whatever the states
    assert coord_mod._car_to_follow(data, "T-3df0", "S-409a") == "T-3df0"


async def test_after_a_poll_with_no_car_a_read_stays_on_the_last_followed(
    make_coord,
) -> None:
    # E.ON lists the Tesla first and is managing neither
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.device_id = None
    listed = {"devices": [TESLA, SKODA]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=listed)):
        assert await coord.async_linked_vehicle_id() == "S-409a"
