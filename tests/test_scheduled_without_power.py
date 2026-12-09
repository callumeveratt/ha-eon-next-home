"""A slot needs sustained, valid charger measurements before raising a problem."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.eon_next_home.binary_sensor import ScheduledWithoutPower


@pytest.mark.parametrize(("reading", "unit"), [("0.08", "kW"), ("80", "W")])
async def test_missing_power_grace_and_recovery(hass, monkeypatch, reading, unit):
    now = datetime.now(UTC)
    slot = {"start": now.isoformat(), "end": (now + timedelta(minutes=30)).isoformat()}
    coordinator = SimpleNamespace(
        account_number="abc",
        device_info={},
        data={"plannedDispatches": [slot]},
        last_update_success=True,
    )
    sensor = ScheduledWithoutPower(coordinator, "sensor.charger_power")
    sensor.hass = hass
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    def check(expected):
        sensor._schedule_next_boundary()
        assert sensor.is_on is expected

    check(None)
    hass.states.async_set(
        "sensor.charger_power", reading, {"unit_of_measurement": unit}
    )
    check(False)
    now += timedelta(minutes=5)
    check(True)
    hass.states.async_set("sensor.charger_power", "unavailable")
    check(None)
    hass.states.async_set(
        "sensor.charger_power", reading, {"unit_of_measurement": unit}
    )
    check(False)
    now += timedelta(minutes=5)
    check(True)
    hass.states.async_set("sensor.charger_power", "7", {"unit_of_measurement": "kW"})
    check(False)
    now += timedelta(minutes=9)
    check(None)
    now += timedelta(minutes=12)
    check(False)
