"""Tests for the EV's Kraken device state (status.currentState / isSuspended).

E.ON's app shows a car as "unplugged" when Kraken's SmartFlexDeviceState says it
can't smart-charge it. These pin down the two entities built from that state and the
fallback that keeps the integration working if E.ON's schema lacks the fields.
"""

from __future__ import annotations

import pytest

from custom_components.eon_next_home.binary_sensor import _smart_control_ready
from custom_components.eon_next_home.const import (
    QUERY_EV_DATA,
    SMART_CONTROL_READY_STATES,
)
from custom_components.eon_next_home.sensor import _device_state, _device_state_attrs


def _data(state=None, suspended=None, device_type="ELECTRIC_VEHICLES", extra=()):
    status = {"current": "LIVE"}
    if state is not None:
        status["currentState"] = state
    if suspended is not None:
        status["isSuspended"] = suspended
    return {
        "devices": [
            *extra,
            {
                "id": "ev1",
                "deviceType": device_type,
                "name": "Tesla Model 3",
                "status": status,
            },
        ]
    }


# ── Entities ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "state", ["SMART_CONTROL_CAPABLE", "SMART_CONTROL_IN_PROGRESS", "BOOSTING"]
)
def test_ready_when_kraken_can_smart_charge(state) -> None:
    assert _smart_control_ready(_data(state)) is True


@pytest.mark.parametrize(
    "state",
    [
        "SMART_CONTROL_NOT_AVAILABLE",
        "SMART_CONTROL_OFF",
        "LOST_CONNECTION",
        "SETUP_COMPLETE",
        "TEST_CHARGE_NOT_AVAILABLE",
        "SOMETHING_NEW",
    ],
)
def test_not_ready_for_any_other_state(state) -> None:
    assert _smart_control_ready(_data(state)) is False


def test_ready_ignores_case() -> None:
    assert _smart_control_ready(_data("smart_control_capable")) is True


@pytest.mark.parametrize(
    "data", [_data(), _data(""), {"devices": []}, {}, {"devices": None}]
)
def test_ready_is_unknown_without_a_state(data) -> None:
    assert _smart_control_ready(data) is None


def test_ready_reads_the_ev_not_the_first_device() -> None:
    charger = {
        "id": "cp1",
        "deviceType": "CHARGE_POINTS",
        "status": {"currentState": "LOST_CONNECTION"},
    }
    assert _smart_control_ready(_data("SMART_CONTROL_CAPABLE", extra=[charger])) is True


def test_ready_states_are_the_three_controllable_ones() -> None:
    assert {
        "SMART_CONTROL_CAPABLE",
        "SMART_CONTROL_IN_PROGRESS",
        "BOOSTING",
    } == SMART_CONTROL_READY_STATES


def test_state_sensor_lowercases_the_kraken_state() -> None:
    assert (
        _device_state(_data("SMART_CONTROL_NOT_AVAILABLE"))
        == "smart_control_not_available"
    )


@pytest.mark.parametrize("data", [_data(), _data(""), {"devices": []}, {}])
def test_state_sensor_is_unknown_without_a_state(data) -> None:
    assert _device_state(data) is None


def test_state_sensor_reports_suspension() -> None:
    assert _device_state_attrs(_data("SMART_CONTROL_OFF", suspended=True)) == {
        "suspended": True
    }
    assert _device_state_attrs(_data("SMART_CONTROL_CAPABLE")) == {"suspended": None}


def test_the_devices_query_asks_for_the_state() -> None:
    assert "current currentState isSuspended" in QUERY_EV_DATA
    # ...and the car's charge level and its own charge limit (Smart Charge No Plan)
    assert (
        "... on SmartFlexVehicleStatus { stateOfCharge { value timestamp } stateOfChargeLimit { upperSocLimit } }"
        in QUERY_EV_DATA
    )


# ── Smart Charge Device Active ───────────────────────────────────────────────


def _device_live(devices) -> bool | None:
    from custom_components.eon_next_home.binary_sensor import (
        BINARY_SENSOR_DESCRIPTIONS,
    )
    from custom_components.eon_next_home.coordinator import _with_legacy_keys

    (live,) = [d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "device_live"]
    return live.value_fn(_with_legacy_keys({"devices": devices}))


@pytest.mark.parametrize(
    ("status", "live"),
    [
        ({"current": "LIVE"}, True),
        ({"current": "PENDING"}, False),
        # E.ON gives no status: off, not an error on every update
        ({}, False),
        (None, False),
    ],
)
def test_device_active_reads_the_status(status, live) -> None:
    device = {"id": "ev1", "deviceType": "ELECTRIC_VEHICLES", "status": status}
    assert _device_live([device]) is live


def test_device_active_is_off_with_no_car() -> None:
    assert _device_live([]) is False
