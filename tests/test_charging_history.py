"""Tests for the charging history coordinator and its two sensors."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import DOMAIN
from custom_components.eon_next_home.history import (
    HISTORY_SCAN_INTERVAL,
    QUERY_CHARGING_HISTORY,
    EonNextChargingHistoryCoordinator,
    parse_completed,
    parse_sessions,
)
from custom_components.eon_next_home.sensor import (
    EonNextCharged24hSensor,
    EonNextLastSessionSensor,
)

NOW = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)

# Shapes as E.ON returned them on 3 Dec 2026 (oldest first)
SESSIONS = [
    {
        "node": {
            "start": "2026-11-29T16:56:00+00:00",
            "end": "2026-11-30T06:15:00+00:00",
            "stateOfChargeChange": "11.8",
            "stateOfChargeFinal": "80.3",
            "energyAdded": {"value": "37.37", "unit": "KILOWATT_HOUR"},
        }
    },
    {
        "node": {
            "start": "2026-12-03T19:30:00+00:00",
            "end": "2026-12-03T19:33:39+00:00",
            "stateOfChargeChange": "0.0",
            "stateOfChargeFinal": "20.1",
            "energyAdded": {"value": "0.0", "unit": "KILOWATT_HOUR"},
        }
    },
    {
        "node": {
            "start": "2026-12-03T19:44:00+00:00",
            "end": "2026-12-03T19:49:38+00:00",
            "stateOfChargeChange": "0.8",
            "stateOfChargeFinal": "20.9",
            "energyAdded": {"value": "590", "unit": "WATT_HOUR"},
        }
    },
]


def _history(sessions=SESSIONS, completed=None, device_type="ELECTRIC_VEHICLES"):
    return {
        "devices": [
            {
                "id": "EV1",
                "deviceType": device_type,
                "chargingSessions": {"edges": sessions},
            }
        ],
        "completedDispatches": completed or [],
    }


# ── Parsing ─────────────────────────────────────────────────────────────────


def test_sessions_newest_first_in_kwh() -> None:
    out = parse_sessions(_history())
    assert [s["start"] for s in out] == [
        "2026-12-03T19:44:00+00:00",
        "2026-12-03T19:30:00+00:00",
        "2026-11-29T16:56:00+00:00",
    ]
    assert out[0] == {
        "start": "2026-12-03T19:44:00+00:00",
        "end": "2026-12-03T19:49:38+00:00",
        "energy_kwh": 0.59,
        "soc_change": 0.8,
        "soc_final": 20.9,
    }
    assert out[2]["energy_kwh"] == 37.37


@pytest.mark.parametrize(
    "energy, expected",
    [
        (None, None),
        ({"value": None, "unit": "KILOWATT_HOUR"}, None),
        ({"value": "x", "unit": "KILOWATT_HOUR"}, None),
        ({"value": "2", "unit": "SOMETHING"}, None),
        ({"value": "2", "unit": None}, 2.0),
        ({"value": "1.5", "unit": "MEGAWATT_HOUR"}, 1500.0),
    ],
)
def test_session_energy_units(energy, expected) -> None:
    out = parse_sessions(_history([{"node": {"start": "s", "energyAdded": energy}}]))
    assert out[0]["energy_kwh"] == expected


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"devices": None},
        _history(device_type="HEAT_PUMPS"),
        _history(sessions=[None, {"node": None}, {"node": {"start": None}}]),
        {"devices": [{"deviceType": "ELECTRIC_VEHICLES", "chargingSessions": None}]},
    ],
)
def test_no_sessions(data) -> None:
    assert parse_sessions(data) == []


def test_completed_slots_in_the_last_24_hours() -> None:
    completed = [
        {
            "start": "2026-12-03T21:30:00+00:00",
            "end": "2026-12-03T22:00:00+00:00",
            "delta": "-3.70",
            "meta": {"source": "unknown", "location": "AT_HOME"},
        },
        {
            "start": "2026-12-03T21:00:00+00:00",
            "end": "2026-12-03T21:30:00+00:00",
            "delta": "-3.83",
            "meta": {"location": "AWAY"},
        },
        # Ended exactly 24 h ago: outside the window
        {
            "start": "2026-12-03T06:30:00+00:00",
            "end": "2026-12-03T07:00:00+00:00",
            "delta": "-9",
            "meta": None,
        },
        {
            "start": "2026-12-04T06:00:00+00:00",
            "end": "2026-12-04T06:30:00+00:00",
            "delta": None,
            "meta": {},
        },
        {"start": "x", "end": "not a date", "delta": "-1"},
        {"start": "x", "end": "2026-12-04T06:30:00", "delta": "-1"},  # no offset
    ]
    out = parse_completed({"completedDispatches": completed}, NOW)
    assert out == {
        "total_kwh": 7.53,
        "slots": [
            {
                "start": "2026-12-03T21:00:00+00:00",
                "end": "2026-12-03T21:30:00+00:00",
                "energy_kwh": 3.83,
                "location": "away",
            },
            {
                "start": "2026-12-03T21:30:00+00:00",
                "end": "2026-12-03T22:00:00+00:00",
                "energy_kwh": 3.7,
                "location": "at_home",
            },
            {
                "start": "2026-12-04T06:00:00+00:00",
                "end": "2026-12-04T06:30:00+00:00",
                "energy_kwh": None,
                "location": None,
            },
        ],
    }


def test_no_completed_slots() -> None:
    assert parse_completed({}, NOW) == {"total_kwh": 0.0, "slots": []}


# ── Coordinator ─────────────────────────────────────────────────────────────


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
    )
    entry.add_to_hass(hass)
    c = coord_mod.EonNextEVCoordinator(hass, entry)
    yield c
    await c._session.close()


async def test_coordinator_polls_every_30_minutes(hass, ev) -> None:
    history = EonNextChargingHistoryCoordinator(hass, ev)
    assert history.update_interval.total_seconds() == HISTORY_SCAN_INTERVAL * 60 == 1800


async def test_coordinator_fetches_and_parses(hass, ev) -> None:
    ev.data = {"devices": _history()["devices"]}
    history = EonNextChargingHistoryCoordinator(hass, ev)
    reply = _history(
        completed=[{"start": "a", "end": "2026-12-04T06:30:00+00:00", "delta": "-2"}]
    )
    with (
        patch.object(ev, "async_graphql_query", AsyncMock(return_value=reply)) as q,
        patch(
            "custom_components.eon_next_home.history.dt_util.utcnow", return_value=NOW
        ),
    ):
        data = await history._async_update_data()
    q.assert_awaited_once_with(QUERY_CHARGING_HISTORY, {"accountNumber": "A-1"})
    assert data["sessions"][0]["energy_kwh"] == 0.59
    assert data["completed"]["total_kwh"] == 2.0


def test_query_asks_for_sessions_and_completed_dispatches() -> None:
    assert "chargingSessions(last: 10)" in QUERY_CHARGING_HISTORY
    assert (
        "completedDispatches(accountNumber: $accountNumber)" in QUERY_CHARGING_HISTORY
    )


# ── Sensors ─────────────────────────────────────────────────────────────────


def _sensors(data):
    history = SimpleNamespace(
        data=data, async_add_listener=lambda *a, **k: lambda: None
    )
    ev = SimpleNamespace(account_number="A-1", device_info={})
    return EonNextLastSessionSensor(history, ev), EonNextCharged24hSensor(history, ev)


def test_sensors_with_data() -> None:
    sessions = parse_sessions(_history())
    completed = {"total_kwh": 7.53, "slots": [{"start": "a"}]}
    last, day = _sensors({"sessions": sessions, "completed": completed})
    assert last.native_value == 0.59
    assert last.extra_state_attributes == {
        "start": "2026-12-03T19:44:00+00:00",
        "end": "2026-12-03T19:49:38+00:00",
        "soc_change": 0.8,
        "soc_final": 20.9,
        "recent_sessions": sessions,
    }
    assert day.native_value == 7.53
    assert day.extra_state_attributes == {"slots": [{"start": "a"}]}
    assert (last.unique_id, day.unique_id) == (
        "A-1_last_charging_session",
        "A-1_charged_last_24h",
    )
    assert (last.native_unit_of_measurement, day.device_class) == ("kWh", "energy")


def test_last_session_skips_sessions_that_added_nothing() -> None:
    # Newest first: a plug-in blip that added nothing, then a real charge
    sessions = [
        {
            "start": "2026-12-04T07:10:00+00:00",
            "end": "2026-12-04T07:12:00+00:00",
            "energy_kwh": 0.0,
            "soc_change": 0.0,
            "soc_final": 95.0,
        },
        {
            "start": "2026-12-03T19:49:00+00:00",
            "end": "2026-12-04T04:00:00+00:00",
            "energy_kwh": 58.4,
            "soc_change": 74.1,
            "soc_final": 95.0,
        },
    ]
    last, _ = _sensors({"sessions": sessions})
    assert last.native_value == 58.4
    assert last.extra_state_attributes["start"] == "2026-12-03T19:49:00+00:00"
    assert last.extra_state_attributes["recent_sessions"] == sessions


def test_a_session_below_zero_counts_as_adding_nothing() -> None:
    # Plugged in all afternoon without charging, before E.ON corrected it to 0
    drained = {
        "node": {
            "start": "2026-12-29T12:12:00+00:00",
            "end": "2026-12-29T18:35:49+00:00",
            "stateOfChargeChange": "-1",
            "stateOfChargeFinal": "37",
            "energyAdded": {"value": "-0.58", "unit": "KILOWATT_HOUR"},
        }
    }
    sessions = parse_sessions(_history([drained, *SESSIONS]))
    assert (sessions[0]["energy_kwh"], sessions[0]["soc_change"]) == (0.0, -1.0)
    last, _ = _sensors({"sessions": sessions})
    assert last.native_value == 0.59

    # The only session E.ON lists
    last, _ = _sensors({"sessions": parse_sessions(_history([drained]))})
    assert last.native_value == 0.0


def test_last_session_is_zero_when_nothing_added_anything() -> None:
    sessions = [{"start": "b", "energy_kwh": 0.0}, {"start": "a", "energy_kwh": None}]
    last, _ = _sensors({"sessions": sessions})
    assert last.native_value == 0.0
    assert last.extra_state_attributes["start"] == "b"


def test_long_attributes_are_not_recorded() -> None:
    last, day = _sensors(None)
    assert "recent_sessions" in last._unrecorded_attributes
    assert "slots" in day._unrecorded_attributes


@pytest.mark.parametrize("data", [None, {}, {"sessions": [], "completed": None}])
def test_sensors_without_data(data) -> None:
    last, day = _sensors(data)
    assert last.native_value is None
    assert last.extra_state_attributes["recent_sessions"] == []
    assert day.native_value is None
    assert day.extra_state_attributes == {"slots": []}
