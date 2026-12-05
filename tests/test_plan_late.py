"""Tests for the Smart Charge Plan Late sensor.

On 4 Dec 2026 E.ON planned 02:00-07:00 against a 04:00 ready-by time, so the
car wouldn't have been ready. The sensor turns on in that case, so an
automation can re-plan or warn before the morning.
"""
from __future__ import annotations

import zoneinfo
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.util import dt as dt_util

from custom_components.eon_next_home import binary_sensor as bs

LONDON = zoneinfo.ZoneInfo("Europe/London")
DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


@pytest.fixture(autouse=True)
def london():
    """Home Assistant's time zone: the ready-by time is local, the slots UTC."""
    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(LONDON)
    yield
    dt_util.set_default_time_zone(previous)


def _data(slots, schedules=None):
    """Coordinator data: planned slots (UTC strings) and the EV's schedules."""
    if schedules is None:
        schedules = [{"dayOfWeek": d, "time": "04:00:00", "max": 100.0} for d in DAYS]
    return {
        "plannedDispatches": [{"start": s, "end": e} for s, e in slots],
        "devices": [{"id": "DEV1", "deviceType": "ELECTRIC_VEHICLES", "preferences": {"schedules": schedules}}],
    }


DEVICE = {"identifiers": {("eon_next_home", "A-1")}}


def _sensor(data):
    coordinator = SimpleNamespace(
        data=data,
        account_number="A-1",
        device_info=DEVICE,
        async_add_listener=lambda *a, **k: (lambda: None),
    )
    return bs.EonNextPlanLateBinarySensor(coordinator)


def test_identity() -> None:
    sensor = _sensor(_data([]))
    assert sensor.unique_id == "A-1_plan_late"
    assert sensor.name == "Smart Charge Plan Late"
    assert sensor.device_class is BinarySensorDeviceClass.PROBLEM
    assert sensor.has_entity_name is True
    assert sensor.device_info is DEVICE


def test_the_friday_night_plan_is_late() -> None:
    # Friday 4 Dec: slots 02:00-06:00, 06:00-06:30, 06:30-07:00 (UTC = London in
    # December), ready by 04:00
    sensor = _sensor(_data([
        ("2026-12-05T02:00:00+00:00", "2026-12-05T06:00:00+00:00"),
        ("2026-12-05T06:30:00+00:00", "2026-12-05T07:00:00+00:00"),
        ("2026-12-05T06:00:00+00:00", "2026-12-05T06:30:00+00:00"),
    ]))
    assert sensor.is_on is True
    assert sensor.extra_state_attributes == {
        "plan_end": "2026-12-05T07:00:00+00:00",
        "ready_by": "2026-12-05T04:00:00+00:00",
        "minutes_late": 180,
    }


def test_the_replanned_one_is_on_time() -> None:
    sensor = _sensor(_data([
        ("2026-12-04T21:30:00+00:00", "2026-12-04T23:00:00+00:00"),
        ("2026-12-04T23:00:00+00:00", "2026-12-05T04:00:00+00:00"),
    ]))
    # Ending exactly at the ready-by time is on time
    assert sensor.is_on is False
    assert sensor.extra_state_attributes == {
        "plan_end": "2026-12-05T04:00:00+00:00",
        "ready_by": "2026-12-05T04:00:00+00:00",
        "minutes_late": 0,
    }


def test_one_minute_late_is_late() -> None:
    sensor = _sensor(_data([("2026-12-05T02:00:00+00:00", "2026-12-05T04:01:00+00:00")]))
    assert sensor.is_on is True
    assert sensor.extra_state_attributes["minutes_late"] == 1
    sensor = _sensor(_data([("2026-12-05T02:00:00+00:00", "2026-12-05T04:00:59+00:00")]))
    assert sensor.is_on is True
    assert sensor.extra_state_attributes["minutes_late"] == 0


def test_the_deadline_follows_the_plans_first_slot_not_now() -> None:
    # A plan already under way at 02:00 still has to meet today's 04:00
    sensor = _sensor(_data([("2026-12-05T02:00:00+00:00", "2026-12-05T05:00:00+00:00")]))
    assert sensor.extra_state_attributes["ready_by"] == "2026-12-05T04:00:00+00:00"
    # A slot starting at exactly the ready-by time is measured against the next day's
    sensor = _sensor(_data([("2026-12-05T04:00:00+00:00", "2026-12-05T05:00:00+00:00")]))
    assert sensor.extra_state_attributes["ready_by"] == "2026-12-06T04:00:00+00:00"
    assert sensor.is_on is False


def test_each_day_uses_its_own_ready_by_time() -> None:
    schedules = [{"dayOfWeek": d, "time": "07:00:00", "max": 80.0} for d in DAYS[:5]]
    schedules += [{"dayOfWeek": d, "time": "10:00:00", "max": 80.0} for d in DAYS[5:]]
    # Saturday morning: 10:00, so a plan to 09:00 is fine
    sensor = _sensor(_data([("2026-12-05T02:00:00+00:00", "2026-12-05T09:00:00+00:00")], schedules))
    assert sensor.extra_state_attributes["ready_by"] == "2026-12-05T10:00:00+00:00"
    assert sensor.is_on is False
    # Monday morning: 07:00, so the same plan is late
    sensor = _sensor(_data([("2026-12-07T02:00:00+00:00", "2026-12-07T09:00:00+00:00")], schedules))
    assert sensor.extra_state_attributes["ready_by"] == "2026-12-07T07:00:00+00:00"
    assert sensor.is_on is True


def test_days_with_no_time_are_skipped() -> None:
    # Only Wednesday has a time; a plan from Saturday is measured against it
    schedules = [{"dayOfWeek": "WEDNESDAY", "time": "06:00:00", "max": 80.0}, {"dayOfWeek": "MONDAY", "time": None}, None]
    sensor = _sensor(_data([("2026-12-05T02:00:00+00:00", "2026-12-05T03:00:00+00:00")], schedules))
    assert sensor.extra_state_attributes["ready_by"] == "2026-12-09T06:00:00+00:00"
    # A full week ahead is still found: a plan starting Wednesday 07:00 meets
    # next Wednesday's 06:00
    sensor = _sensor(_data([("2026-12-09T07:00:00+00:00", "2026-12-09T08:00:00+00:00")], schedules))
    assert sensor.extra_state_attributes["ready_by"] == "2026-12-16T06:00:00+00:00"


def test_ready_by_is_local_time_across_the_clock_change() -> None:
    # Summer time: 04:00 in London is 03:00 UTC
    sensor = _sensor(_data([("2026-07-01T01:00:00+00:00", "2026-07-01T03:30:00+00:00")]))
    assert sensor.extra_state_attributes["ready_by"] == "2026-07-01T04:00:00+01:00"
    assert sensor.is_on is True
    assert sensor.extra_state_attributes["minutes_late"] == 30


def test_nothing_planned_is_not_late() -> None:
    assert _sensor(_data([])).is_on is False
    assert _sensor(_data([])).extra_state_attributes == {"plan_end": None, "ready_by": None, "minutes_late": 0}
    # Slots without a UTC offset can't be placed in time, so don't count
    assert _sensor(_data([("2026-12-05T02:00:00", "2026-12-05T07:00:00")])).is_on is False
    assert _sensor(_data([("", "2026-12-05T07:00:00+00:00"), (None, None)])).is_on is False


def test_unknown_without_ready_by_times_or_data() -> None:
    no_times = _sensor(_data([("2026-12-05T02:00:00+00:00", "2026-12-05T07:00:00+00:00")], schedules=[]))
    assert no_times.is_on is None
    assert no_times.extra_state_attributes == {
        "plan_end": "2026-12-05T07:00:00+00:00",
        "ready_by": None,
        "minutes_late": 0,
    }
    no_car = _sensor({"plannedDispatches": [{"start": "2026-12-05T02:00:00+00:00", "end": "2026-12-05T07:00:00+00:00"}]})
    assert no_car.is_on is None
    assert _sensor(None).is_on is None
    assert _sensor({}).is_on is None
    assert _sensor({"plannedDispatches": []}).is_on is False


def test_ready_by_after_returns_an_aware_local_time() -> None:
    moment = datetime(2026, 12, 5, 2, 0, tzinfo=dt_util.UTC)
    ready = bs._ready_by_after(moment, _data([]))
    assert ready == moment + timedelta(hours=2)
    assert ready.tzinfo == LONDON
    assert bs._ready_by_after(moment, None) is None


def test_slot_active_still_uses_the_shared_slot_parsing() -> None:
    coordinator = SimpleNamespace(
        data=_data([("2026-12-05T06:00:00+00:00", "2026-12-05T07:00:00+00:00"), ("2026-12-05T02:00:00+00:00", "2026-12-05T03:00:00+00:00")]),
        account_number="A-1",
        device_info={},
        async_add_listener=lambda *a, **k: (lambda: None),
    )
    sensor = bs.EonNextSlotActiveBinarySensor(coordinator)
    assert [s.hour for s, _ in sensor._slots()] == [2, 6]
