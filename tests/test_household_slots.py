"""Every car's smart slots make the whole home cheap (household_slots).

On Next Drive Smart, E.ON bills the whole home at the off-peak rate while any
car on the account has a smart slot running, not only the car the EV entities
follow. Cheap Rate, Cheap Until and Effective Rate count every car's; Planned
Cost still prices only the followed car's charge.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from test_cheap_rate import NOW, OFF_PEAK, PEAK, _at, _coordinators, _slot, _tariff

from custom_components.eon_next_home import binary_sensor as bs
from custom_components.eon_next_home import energy_entity
from custom_components.eon_next_home import sensor as sn
from custom_components.eon_next_home.energy_entity import household_slots


def _raw(start, end, kind="SMART"):
    """A slot as flexPlannedDispatches gives it (each car's plan in ev_fleet)."""
    return {"start": start, "end": end, "type": kind}


def _t(hour, minute=0):
    return datetime(2026, 12, 5, hour, minute, tzinfo=UTC)


def _iso(hour, minute=0):
    return _t(hour, minute).isoformat()


def _fleet(*cars, followed=(), devices=None):
    """EV data: the followed car's legacy slots plus each car's own plan."""
    return {
        "plannedDispatches": list(followed),
        "ev_fleet": [
            {"id": car_id, "plan": plan, **extra} for car_id, plan, extra in cars
        ],
        "devices": devices or [],
    }


def test_without_a_fleet_the_followed_cars_smart_slots_count() -> None:
    data = {
        "plannedDispatches": [
            _slot(_iso(2), _iso(3)),
            _slot(_iso(3), _iso(4)),
            _slot(_iso(5), _iso(6), "bump-charge"),
        ]
    }
    assert household_slots(data) == [(_t(2), _t(4))]
    assert household_slots(None) == []
    assert household_slots({"ev_fleet": []}) == []


def test_every_cars_smart_slots_count_joined_where_they_meet() -> None:
    data = _fleet(
        ("CAR1", [_raw(_iso(1), _iso(3)), _raw(_iso(10), _iso(11))], {}),
        (
            "CAR2",
            [
                _raw(_iso(2), _iso(4)),  # overlaps CAR1's
                _raw(_iso(4), _iso(5)),  # starts as that one ends
                _raw(_iso(1, 30), _iso(2)),  # inside one already counted
                _raw(_iso(7), _iso(8)),  # a gap before it
            ],
            {},
        ),
        # The legacy copy of the followed car's plan isn't read alongside
        followed=[_slot(_iso(20), _iso(21))],
    )
    assert household_slots(data) == [
        (_t(1), _t(5)),
        (_t(7), _t(8)),
        (_t(10), _t(11)),
    ]


def test_only_smart_slots_count() -> None:
    data = _fleet(
        (
            "CAR1",
            [
                _raw(_iso(1), _iso(2), "BOOST"),
                _raw(_iso(3), _iso(4), "TEST"),
                {"start": _iso(5), "end": _iso(6)},
                _raw(_iso(7), _iso(8), "smart"),
                _raw(_iso(9), _iso(10)),
            ],
            {},
        )
    )
    assert household_slots(data) == [(_t(9), _t(10))]


def test_a_suspended_cars_slots_dont_count() -> None:
    data = _fleet(
        ("CAR1", [_raw(_iso(1), _iso(2))], {}),
        ("CAR2", [_raw(_iso(3), _iso(4))], {}),
        devices=[
            {"id": "CAR1", "status": {"isSuspended": True}},
            {"id": "CAR2", "status": {"isSuspended": False}},
            {"id": "CAR3"},
        ],
    )
    assert household_slots(data) == [(_t(3), _t(4))]


def test_a_stale_plan_doesnt_count() -> None:
    plan = [_raw(_iso(1), _iso(2))]
    assert household_slots(_fleet(("CAR2", plan, {"stale": False}))) == [(_t(1), _t(2))]
    assert household_slots(_fleet(("CAR2", plan, {"stale": True}))) == []


def test_a_car_listed_twice_counts_its_last_plan_only() -> None:
    data = _fleet(
        ("CAR2", [_raw(_iso(1), _iso(2))], {}),
        ("CAR2", [_raw(_iso(3), _iso(4))], {}),
    )
    assert household_slots(data) == [(_t(3), _t(4))]


def test_slots_that_cant_be_placed_are_skipped() -> None:
    data = _fleet(
        (
            "CAR1",
            [
                "not a slot",
                _raw(1797600000, _iso(2)),
                _raw(_iso(1), None),
                _raw("2026-13-40T01:00:00+00:00", _iso(2)),
                _raw("2026-12-05T01:00:00", _iso(2)),
                _raw(_iso(1), "2026-12-05T02:00:00"),
                _raw(_iso(3), _iso(3)),  # empty
                _raw(_iso(5), _iso(4)),  # reversed
                _raw("not a time", _iso(2)),
                _raw(_iso(6), _iso(7)),
            ],
            {},
        ),
        ("CAR2", "not a list", {}),
        ("CAR3", None, {}),
    )
    data["ev_fleet"].append("not a car")
    assert household_slots(data) == [(_t(6), _t(7))]


def test_times_with_different_offsets_are_the_same_instants() -> None:
    data = _fleet(
        ("CAR1", [_raw("2026-12-05T03:00:00+01:00", "2026-12-05T04:00:00+01:00")], {}),
        ("CAR2", [_raw(_iso(3), _iso(4))], {}),
    )
    assert household_slots(data) == [(_t(2), _t(4))]


def _two_car_ev(other_car_slots):
    """The followed car has nothing planned; the other car has its own slots."""
    tariffs, ev = _coordinators(_tariff())
    ev.data = _fleet(("CAR1", [], {}), ("CAR2", other_car_slots, {}))
    return tariffs, ev


def test_another_cars_slot_makes_the_home_cheap() -> None:
    tariffs, ev = _two_car_ev([_raw(_iso(13, 30), _iso(14, 30))])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    rate = sn.EonNextEffectiveRateSensor(tariffs, ev)
    with _at(NOW):
        assert cheap.is_on is True
        assert cheap.extra_state_attributes["reason"] == "smart_charge_slot"
        assert rate.native_value == OFF_PEAK
    # Not once the plan can't be read
    ev.last_update_success = False
    with _at(NOW):
        assert cheap.is_on is False
        assert rate.native_value == PEAK


def test_planned_cost_wakes_for_its_own_cars_slots_only() -> None:
    tariffs, ev = _two_car_ev([_raw(_iso(15), _iso(16))])
    ev.data["plannedDispatches"] = [_slot(_iso(17), _iso(18))]
    ev.device_info = {}
    cost = sn.EonNextPlannedCostSensor(tariffs, ev)
    assert cost._cheap_spans() == [(_t(17), _t(18))]


async def test_the_home_wakes_at_another_cars_slot_boundaries(hass) -> None:
    tariffs, ev = _two_car_ev([_raw(_iso(15), _iso(16))])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    cheap.hass = hass
    cheap.entity_id = "binary_sensor.electricity_cheap_rate"
    tracked = []

    def track(_hass, _action, when):
        tracked.append(when)
        return lambda: tracked.append(("cancelled", when))

    with (
        _at(NOW),
        patch.object(energy_entity, "async_track_point_in_utc_time", side_effect=track),
        patch.object(cheap, "async_write_ha_state"),
    ):
        await cheap.async_added_to_hass()
        assert _t(15) in tracked
        # Removing the entity cancels the wake-up
        tracked.clear()
        await cheap.async_will_remove_from_hass()
    assert ("cancelled", _t(15)) in tracked
    assert cheap._unsub_slot is None


def test_cheap_until_joins_every_cars_slots() -> None:
    """One car's slot running into another's is one cheap stretch."""
    tariffs, ev = _coordinators(_tariff())
    ev.data = _fleet(
        ("CAR1", [_raw(_iso(13, 30), _iso(14, 30))], {}),
        ("CAR2", [_raw(_iso(14, 30), _iso(16)), _raw(_iso(18), _iso(19))], {}),
    )
    until = sn.EonNextCheapUntilSensor(tariffs, ev)
    with _at(NOW):
        assert until.native_value == _t(16)
        attrs = until.extra_state_attributes
        assert attrs["next_start"] == _iso(18)
        assert attrs["next_end"] == _iso(19)
        assert attrs["reason"] == "smart_charge_slot"
        # The other car's plan stops counting once it's too old to trust
        ev.data["ev_fleet"][1]["stale"] = True
        assert until.native_value == _t(14, 30)
        # and no car's counts while the EV updates are failing
        ev.last_update_success = False
        assert until.native_value is None


def test_a_slot_later_today_isnt_cheap_yet() -> None:
    tariffs, ev = _two_car_ev([_raw(_iso(15), _iso(16))])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    with _at(NOW):
        assert cheap.is_on is False
    with _at(_t(16) - timedelta(microseconds=1)):
        assert cheap.is_on is True
    with _at(_t(16)):
        assert cheap.is_on is False
