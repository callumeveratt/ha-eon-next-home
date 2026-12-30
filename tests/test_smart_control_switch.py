"""Tests for the Smart Charging switch (suspend / resume E.ON's smart control)."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.eon_next_home.switch import (
    MUTATION_SMART_CONTROL,
    EonNextEVSmartControlSwitch,
)


def _data(suspended):
    status = {"current": "LIVE"}
    if suspended is not None:
        status["isSuspended"] = suspended
    return {
        "devices": [{"id": "EV1", "deviceType": "ELECTRIC_VEHICLES", "status": status}]
    }


def _switch(data, ev_device_id="EV1", device_id="DEV1", linked="EV1"):
    coordinator = SimpleNamespace(
        data=data,
        account_number="A-1",
        device_info={},
        ev_device_id=ev_device_id,
        paused_vehicles=frozenset(),
        pausing=Mock(return_value=nullcontext()),
        device_id=device_id,
        async_check_shown_vehicle=AsyncMock(return_value=linked),
        async_graphql_mutation=AsyncMock(),
        async_request_refresh=AsyncMock(),
        async_add_listener=lambda *a, **k: lambda: None,
    )
    switch = EonNextEVSmartControlSwitch(coordinator)
    switch.async_write_ha_state = lambda: None
    return switch, coordinator


@pytest.mark.parametrize("suspended, on", [(False, True), (True, False)])
def test_state_follows_is_suspended(suspended, on) -> None:
    switch, _ = _switch(_data(suspended))
    assert switch.is_on is on
    assert switch.assumed_state is False


@pytest.mark.parametrize("data", [None, {}, {"devices": []}, _data(None), _data("yes")])
def test_unknown_without_a_reported_state(data) -> None:
    switch, _ = _switch(data)
    assert switch.is_on is None


def test_identity() -> None:
    switch, _ = _switch({})
    assert switch.unique_id == "A-1_smart_control"
    assert switch.name == "Smart Charging"


async def test_turn_off_suspends_then_refreshes() -> None:
    switch, coord = _switch(_data(False))
    await switch.async_turn_off()
    coord.async_graphql_mutation.assert_awaited_once_with(
        MUTATION_SMART_CONTROL, {"deviceId": "EV1", "action": "SUSPEND"}
    )
    coord.pausing.assert_called_once_with("EV1")
    coord.async_request_refresh.assert_awaited_once()
    # Shown as off straight away, until fresh data arrives
    assert switch.is_on is False
    assert switch.assumed_state is True


async def test_turn_on_resumes() -> None:
    switch, coord = _switch(_data(True))
    await switch.async_turn_on()
    coord.async_graphql_mutation.assert_awaited_once_with(
        MUTATION_SMART_CONTROL, {"deviceId": "EV1", "action": "UNSUSPEND"}
    )
    assert switch.is_on is True


async def test_a_refusal_is_reported() -> None:
    switch, coord = _switch(_data(False))
    coord.async_check_shown_vehicle.side_effect = ServiceValidationError("not this car")
    with pytest.raises(
        ServiceValidationError,
        match="^Can't suspend smart charging: not this car$",
    ):
        await switch.async_turn_off()
    coord.async_graphql_mutation.assert_not_awaited()
    assert switch.is_on is True
    assert switch.assumed_state is False


@pytest.mark.parametrize(
    "error",
    [UpdateFailed("nope"), aiohttp.ClientConnectionError("nope"), TimeoutError()],
)
async def test_refuses_when_the_linked_car_cant_be_read(error) -> None:
    switch, coord = _switch(_data(True))
    coord.async_check_shown_vehicle.side_effect = error
    with pytest.raises(
        HomeAssistantError,
        match="^Couldn't resume smart charging: couldn't check which car",
    ):
        await switch.async_turn_on()
    coord.async_graphql_mutation.assert_not_awaited()
    assert switch.is_on is False
    assert switch.assumed_state is False


@pytest.mark.parametrize(
    "error",
    [
        UpdateFailed("GraphQL mutation failed: nope"),
        aiohttp.ClientConnectionError("down"),
        TimeoutError(),
    ],
)
async def test_failure_is_reported_and_rolls_back_the_optimistic_state(error) -> None:
    switch, coord = _switch(_data(False))
    coord.async_graphql_mutation.side_effect = error
    with pytest.raises(HomeAssistantError, match="Couldn't suspend"):
        await switch.async_turn_off()
    coord.async_request_refresh.assert_not_awaited()
    assert switch.is_on is True
    assert switch.assumed_state is False


async def test_fresh_data_clears_the_optimistic_state() -> None:
    switch, coord = _switch(_data(False))
    await switch.async_turn_off()
    coord.data = _data(True)
    with patch(
        "homeassistant.helpers.update_coordinator.CoordinatorEntity._handle_coordinator_update"
    ):
        switch._handle_coordinator_update()
    assert switch.assumed_state is False
    assert switch.is_on is False


def test_mutation_shape() -> None:
    assert (
        "updateDeviceSmartControl(input: { deviceId: $deviceId, action: $action })"
        in MUTATION_SMART_CONTROL
    )
    assert "$deviceId: ID!" in MUTATION_SMART_CONTROL
