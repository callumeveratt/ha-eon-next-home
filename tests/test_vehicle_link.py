"""Tests for the vehicle-link problem binary sensor and repair issue.

E.ON loses its link to the car when the car maker's authorisation lapses or the
car stops responding. Until it is reconnected in the app nothing gets planned, so
the integration surfaces it as a problem sensor and a repair.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.binary_sensor import (
    EonNextVehicleLinkProblemBinarySensor,
)
from custom_components.eon_next_home.const import (
    DOMAIN,
    QUERY_EV_DATA,
    VEHICLE_LINK_BROKEN_STATES,
)
from custom_components.eon_next_home.coordinator import (
    vehicle_link_issue_id,
    vehicle_link_problem,
)


def _ev(state="SMART_CONTROL_CAPABLE", alerts=None, eligible=True):
    return {
        "id": "DEV1",
        "name": "Tesla Model 3",
        "deviceType": "ELECTRIC_VEHICLES",
        "status": {"current": "LIVE", "currentState": state},
        "alerts": alerts if alerts is not None else [],
        "reAuthenticationState": {"isEligible": eligible},
    }


# ── vehicle_link_problem ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "state",
    [
        "SMART_CONTROL_CAPABLE",
        "SMART_CONTROL_IN_PROGRESS",
        "SMART_CONTROL_NOT_AVAILABLE",
        "BOOSTING",
        None,
    ],
)
def test_no_problem_without_alerts_or_a_broken_state(state) -> None:
    assert vehicle_link_problem(_ev(state)) is None


def test_no_problem_for_no_vehicle() -> None:
    assert vehicle_link_problem({}) is None


def test_alert_messages_are_reported_latest_first() -> None:
    ev = _ev(
        alerts=[
            {"message": "Reconnect your Tesla"},
            {"message": "Older"},
            {"message": None},
            None,
        ]
    )
    assert vehicle_link_problem(ev) == "Reconnect your Tesla; Older"


def test_lost_connection_is_a_problem() -> None:
    assert vehicle_link_problem(_ev("LOST_CONNECTION")) == (
        "E.ON has lost the connection to the vehicle (lost_connection)"
    )


def test_failed_authorisation_is_a_problem_and_keeps_alerts() -> None:
    ev = _ev("authentication_failed", alerts=[{"message": "Sign in again"}])
    assert vehicle_link_problem(ev) == (
        "Sign in again; E.ON's authorisation with the car maker failed (authentication_failed)"
    )


def test_broken_states() -> None:
    assert {"AUTHENTICATION_FAILED", "LOST_CONNECTION"} == VEHICLE_LINK_BROKEN_STATES


# ── Binary sensor ───────────────────────────────────────────────────────────


def _sensor(data):
    coordinator = SimpleNamespace(
        data=data,
        account_number="A-1",
        device_info={},
        async_add_listener=lambda *a, **k: lambda: None,
    )
    return EonNextVehicleLinkProblemBinarySensor(coordinator)


def test_sensor_off_when_fine() -> None:
    s = _sensor({"devices": [_ev()]})
    assert s.is_on is False
    assert s.extra_state_attributes == {
        "details": None,
        "alerts": [],
        "reauthentication_supported": True,
    }


def test_sensor_on_with_alerts() -> None:
    s = _sensor(
        {
            "devices": [
                _ev(
                    alerts=[
                        {
                            "message": "Reconnect",
                            "publishedAt": "2026-12-03T20:00:00+00:00",
                        }
                    ],
                    eligible=False,
                )
            ]
        }
    )
    assert s.is_on is True
    assert s.extra_state_attributes == {
        "details": "Reconnect",
        "alerts": [
            {"message": "Reconnect", "published_at": "2026-12-03T20:00:00+00:00"}
        ],
        "reauthentication_supported": False,
    }


@pytest.mark.parametrize(
    "data", [None, {}, {"devices": []}, {"devices": [{"deviceType": "HEAT_PUMPS"}]}]
)
def test_sensor_unknown_without_a_vehicle(data) -> None:
    s = _sensor(data)
    assert s.is_on is None
    assert s.extra_state_attributes["reauthentication_supported"] is None


def test_sensor_identity() -> None:
    s = _sensor({})
    assert s.unique_id == "A-1_vehicle_link_problem"
    assert s.name == "Vehicle Link Problem"


# ── Repair issue ────────────────────────────────────────────────────────────


@pytest.fixture
async def coord(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-1",
        data={
            "account_number": "A-1",
            "api_key": "k",
            "token": "t",
            "token_expiry": int(time.time()) + 10_000,
        },
    )
    entry.add_to_hass(hass)
    c = coord_mod.EonNextEVCoordinator(hass, entry)
    yield c
    await c._session.close()


async def _update(coord, ev):
    replies = [{"devices": [ev]}, {"flexPlannedDispatches": []}]
    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=replies)):
        await coord._async_update_data()
    # The device ID is stored now, so later polls use one request
    coord.device_id = None


async def test_repair_raised_and_cleared(hass, coord) -> None:
    issue_id = vehicle_link_issue_id(coord._entry.entry_id, "DEV1")
    registry = ir.async_get(hass)

    await _update(coord, _ev("LOST_CONNECTION"))
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "vehicle_link_problem"
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_placeholders == {
        "vehicle": "Tesla Model 3",
        "details": "E.ON has lost the connection to the vehicle (lost_connection)",
    }

    await _update(coord, _ev("SMART_CONTROL_CAPABLE"))
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_no_repair_when_there_is_no_vehicle(hass, coord) -> None:
    with patch.object(
        coord, "async_graphql_query", AsyncMock(return_value={"devices": []})
    ) as q:
        await coord._async_update_data()
    q.assert_awaited_once_with(QUERY_EV_DATA, {"accountNumber": "A-1"})
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, vehicle_link_issue_id(coord._entry.entry_id, "DEV1")
        )
        is None
    )


async def test_repair_removed_with_the_integration(hass, coord) -> None:
    from custom_components.eon_next_home import async_remove_entry

    await _update(coord, _ev("LOST_CONNECTION"))
    issue_id = vehicle_link_issue_id(coord._entry.entry_id, "DEV1")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await async_remove_entry(hass, coord._entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


def test_the_devices_query_asks_for_alerts_and_reauthentication() -> None:
    assert "alerts { message publishedAt }" in QUERY_EV_DATA
    assert "reAuthenticationState { isEligible }" in QUERY_EV_DATA
