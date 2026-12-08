"""Tests for the previous day consumption and cost sensors."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, State
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from test_energy import FakeKraken, _half_hours, _no_sleep, _setup

from custom_components.eon_next_home.const import DOMAIN
from custom_components.eon_next_home.energy import (
    DayTotal,
    Reading,
    _latest_complete_day,
    _tally_days,
)

LONDON = "Europe/London"
ELEC_KWH = "sensor.e_on_next_electricity_meter_previous_day_consumption"
ELEC_COST = "sensor.e_on_next_electricity_meter_previous_day_cost"
GAS_KWH = "sensor.e_on_next_gas_meter_previous_day_consumption"
GAS_COST = "sensor.e_on_next_gas_meter_previous_day_cost"


def _readings(
    start: datetime,
    count: int,
    kwh: float = 0.5,
    cost: float | None = 0.1,
    property_id: str = "",
) -> list[Reading]:
    start = start.astimezone(UTC)  # as _parse_reading returns them
    return [
        Reading(
            start + timedelta(minutes=30 * i),
            start + timedelta(minutes=30 * (i + 1)),
            kwh,
            cost,
            property_id,
        )
        for i in range(count)
    ]


@pytest.fixture
async def london(hass: HomeAssistant) -> None:
    """Days are UK days, so the clocks changing makes some 23 or 25 hours long."""
    await hass.config.async_set_time_zone(LONDON)


# ── Pure helpers ───────────────────────────────────────────────────────────────


async def test_a_day_runs_from_local_midnight_to_local_midnight(
    hass: HomeAssistant, london
) -> None:
    summer = DayTotal(date(2026, 7, 1))
    assert summer.start == datetime(2026, 6, 30, 23, tzinfo=UTC)
    assert summer.end == datetime(2026, 7, 1, 23, tzinfo=UTC)
    # Clocks go back on 25 Oct 2026: a 25-hour day
    autumn = DayTotal(date(2026, 10, 25))
    assert autumn.end - autumn.start == timedelta(hours=25)
    # Clocks go forward on 29 Mar 2026: a 23-hour day
    spring = DayTotal(date(2026, 3, 29))
    assert spring.end - spring.start == timedelta(hours=23)


@pytest.mark.parametrize(
    ("day", "half_hours"),
    [(date(2026, 7, 1), 48), (date(2026, 10, 25), 50), (date(2026, 3, 29), 46)],
)
async def test_a_day_is_complete_only_once_every_half_hour_is_in(
    hass: HomeAssistant, london, day: date, half_hours: int
) -> None:
    days: dict[date, DayTotal] = {}
    start = DayTotal(day).start
    _tally_days(days, _readings(start, half_hours - 1))
    assert not days[day].is_complete_for("")
    _tally_days(days, _readings(start + timedelta(minutes=30 * (half_hours - 1)), 1))
    assert days[day].is_complete_for("")
    assert set(days) == {day}


async def test_readings_count_towards_the_local_day_they_start_in(
    hass: HomeAssistant, london
) -> None:
    days: dict[date, DayTotal] = {}
    # 22:30 and 23:00 UTC on 1 July are 23:30 on 1 July and 00:00 on 2 July in BST
    _tally_days(
        days, _readings(datetime(2026, 7, 1, 22, 30, tzinfo=UTC), 2, kwh=1.0, cost=0.25)
    )
    assert days[date(2026, 7, 1)].kwh == 1.0
    assert days[date(2026, 7, 2)].kwh == 1.0
    assert days[date(2026, 7, 2)].cost == 0.25


async def test_day_totals_add_up_and_a_missing_cost_leaves_the_day_uncosted(
    hass: HomeAssistant, london
) -> None:
    days: dict[date, DayTotal] = {}
    start = datetime(2026, 11, 2, tzinfo=UTC)
    _tally_days(days, _readings(start, 2, kwh=0.25, cost=0.5))
    _tally_days(days, _readings(start + timedelta(hours=1), 1, kwh=1.5, cost=0.75))
    day = days[date(2026, 11, 2)]
    assert day.kwh == pytest.approx(2.0)
    assert day.cost == pytest.approx(1.75)

    _tally_days(days, _readings(start + timedelta(hours=2), 1, kwh=1.0, cost=None))
    _tally_days(days, _readings(start + timedelta(hours=3), 1, kwh=1.0, cost=0.5))
    assert day.kwh == pytest.approx(4.0)
    assert day.cost is None


async def test_two_properties_add_up_but_each_must_cover_the_day(
    hass: HomeAssistant, london
) -> None:
    days: dict[date, DayTotal] = {}
    start = datetime(2026, 11, 2, tzinfo=UTC)
    _tally_days(days, _readings(start, 24, kwh=1.0, property_id="A"))
    _tally_days(days, _readings(start, 24, kwh=1.0, property_id="B"))
    day = days[date(2026, 11, 2)]
    assert day.kwh == 48.0
    assert not day.is_complete_for("A")
    assert not day.is_complete_for("B")
    assert not day.is_complete_for("C")


async def test_a_day_ahead_on_one_property_waits_for_the_other(
    hass: HomeAssistant, london
) -> None:
    """The reviewer's case: A has all of 3 Nov, B only part of it, so 2 Nov is the latest whole day."""
    days: dict[date, DayTotal] = {}
    _tally_days(
        days, _readings(datetime(2026, 11, 2, tzinfo=UTC), 96, kwh=1.0, property_id="A")
    )
    _tally_days(
        days,
        _readings(datetime(2026, 11, 2, tzinfo=UTC), 48 + 10, kwh=0.5, property_id="B"),
    )
    latest = _latest_complete_day(days)
    assert latest.day == date(2026, 11, 2)
    assert latest.kwh == 48 * 1.0 + 48 * 0.5  # both properties' 2 Nov

    # B's 3 Nov arrives in full
    _tally_days(
        days,
        _readings(datetime(2026, 11, 3, 5, tzinfo=UTC), 38, kwh=0.5, property_id="B"),
    )
    assert _latest_complete_day(days).day == date(2026, 11, 3)


async def test_a_property_without_a_whole_day_does_not_hold_the_others_back(
    hass: HomeAssistant, london
) -> None:
    """A property that has only just started (or ended part-way through a day)."""
    days: dict[date, DayTotal] = {}
    _tally_days(
        days, _readings(datetime(2026, 11, 2, tzinfo=UTC), 96, kwh=1.0, property_id="A")
    )
    _tally_days(
        days,
        _readings(
            datetime(2026, 11, 3, 12, tzinfo=UTC), 24, kwh=0.5, property_id="new"
        ),
    )
    latest = _latest_complete_day(days)
    assert latest.day == date(2026, 11, 3)
    assert latest.kwh == 48 * 1.0 + 24 * 0.5  # the new home's half day is still counted


async def test_latest_complete_day_skips_a_partial_day(
    hass: HomeAssistant, london
) -> None:
    days: dict[date, DayTotal] = {}
    assert _latest_complete_day(days) is None
    # 1 and 2 Nov in full, then half of 3 Nov
    _tally_days(days, _readings(datetime(2026, 11, 1, tzinfo=UTC), 48 * 2 + 24))
    assert _latest_complete_day(days).day == date(2026, 11, 2)
    # Only partial days
    partial: dict[date, DayTotal] = {}
    _tally_days(partial, _readings(datetime(2026, 11, 1, tzinfo=UTC), 47))
    assert _latest_complete_day(partial) is None


# ── Sensors, end to end ────────────────────────────────────────────────────────


async def _refresh(hass: HomeAssistant, entry, fake: FakeKraken) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_sensors_show_the_latest_whole_day(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    london,
) -> None:
    freezer.move_to("2026-11-04T21:00:00+00:00")
    fake = FakeKraken()
    # Electricity: 2 and 3 Nov in full plus 12 hours of 4 Nov; 0.25 kWh per half-hour at 24p
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 11, 2, tzinfo=UTC), 48 * 2 + 24, 0.25, 24.0
    )
    # Gas: 2 Nov in full, 3 Nov partial
    fake.readings["gas"] = _half_hours(
        datetime(2026, 11, 2, tzinfo=UTC), 48 + 10, 1.0, 6.0
    )
    entry = await _setup(hass, fake)
    await async_wait_recording_done(hass)

    kwh = hass.states.get(ELEC_KWH)
    assert float(kwh.state) == pytest.approx(12.0)
    assert kwh.attributes["unit_of_measurement"] == "kWh"
    assert kwh.attributes["device_class"] == "energy"
    assert "state_class" not in kwh.attributes  # a daily figure, not something to sum
    assert kwh.attributes["date"] == "2026-11-03"
    assert kwh.attributes["start"] == "2026-11-03T00:00:00+00:00"
    assert kwh.attributes["end"] == "2026-11-04T00:00:00+00:00"
    assert kwh.attributes["icon"] == "mdi:meter-electric"

    cost = hass.states.get(ELEC_COST)
    assert float(cost.state) == pytest.approx(12.0 * 0.24)
    assert cost.attributes["unit_of_measurement"] == "GBP"
    assert cost.attributes["device_class"] == "monetary"
    assert cost.attributes["date"] == "2026-11-03"

    assert float(hass.states.get(GAS_KWH).state) == pytest.approx(48.0)
    assert hass.states.get(GAS_KWH).attributes["date"] == "2026-11-02"
    assert hass.states.get(GAS_KWH).attributes["icon"] == "mdi:meter-gas"
    assert float(hass.states.get(GAS_COST).state) == pytest.approx(48.0 * 0.06)

    # The rest of 4 Nov arrives the next day
    fake.readings["electricity"] += _half_hours(
        datetime(2026, 11, 4, 12, tzinfo=UTC), 24, 0.5, 24.0
    )
    freezer.move_to("2026-11-05T21:00:00+00:00")
    await _refresh(hass, entry, fake)
    assert float(hass.states.get(ELEC_KWH).state) == pytest.approx(6.0 + 12.0)
    assert hass.states.get(ELEC_KWH).attributes["date"] == "2026-11-04"

    # Nothing new, or nothing at all: keep showing the last whole day
    fake.readings["electricity"] = []
    await _refresh(hass, entry, fake)
    assert float(hass.states.get(ELEC_KWH).state) == pytest.approx(18.0)
    assert hass.states.get(ELEC_KWH).attributes["date"] == "2026-11-04"


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_sensors_are_unknown_until_a_whole_day_is_in(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    london,
) -> None:
    freezer.move_to("2026-11-04T21:00:00+00:00")
    fake = FakeKraken()
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 11, 3, tzinfo=UTC), 20, 0.25, 24.0
    )
    await _setup(hass, fake)
    await async_wait_recording_done(hass)

    for entity_id in (ELEC_KWH, ELEC_COST, GAS_KWH, GAS_COST):
        state = hass.states.get(entity_id)
        assert state.state == "unknown", entity_id
        assert "date" not in state.attributes


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_cost_is_unknown_when_a_half_hour_has_no_cost(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    london,
) -> None:
    freezer.move_to("2026-11-04T21:00:00+00:00")
    fake = FakeKraken()
    rows = _half_hours(datetime(2026, 11, 3, tzinfo=UTC), 48, 0.25, 24.0)
    rows[5] = {**rows[5], "metaData": {"statistics": []}}
    fake.readings["electricity"] = rows
    await _setup(hass, fake)
    await async_wait_recording_done(hass)

    assert float(hass.states.get(ELEC_KWH).state) == pytest.approx(12.0)
    assert hass.states.get(ELEC_COST).state == "unknown"
    assert hass.states.get(ELEC_COST).attributes["date"] == "2026-11-03"


# ── Restoring across a restart ─────────────────────────────────────────────────


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_last_values_are_restored_until_the_import_finishes(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    london,
) -> None:
    freezer.move_to("2026-11-04T21:00:00+00:00")
    attrs = {
        "date": "2026-11-02",
        "start": "2026-11-02T00:00:00+00:00",
        "end": "2026-11-03T00:00:00+00:00",
    }
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(ELEC_KWH, "12.5", attrs),
                {"native_value": 12.5, "native_unit_of_measurement": "kWh"},
            ),
            (
                State(ELEC_COST, "3.1", attrs),
                {"native_value": 3.1, "native_unit_of_measurement": "GBP"},
            ),
            # Restored from before this sensor had a day: nothing to bring back
            (
                State(GAS_KWH, "unknown", {}),
                {"native_value": None, "native_unit_of_measurement": "kWh"},
            ),
        ],
    )
    fake = FakeKraken()  # no readings at all, so the import finds no whole day
    await _setup(hass, fake)
    await async_wait_recording_done(hass)

    kwh = hass.states.get(ELEC_KWH)
    assert float(kwh.state) == 12.5
    assert {k: kwh.attributes[k] for k in attrs} == attrs
    assert float(hass.states.get(ELEC_COST).state) == 3.1
    assert hass.states.get(ELEC_COST).attributes["date"] == "2026-11-02"
    assert hass.states.get(GAS_KWH).state == "unknown"
    assert "date" not in hass.states.get(GAS_KWH).attributes
    assert hass.states.get(GAS_COST).state == "unknown"  # nothing cached at all


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_a_new_day_replaces_the_restored_one(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    london,
) -> None:
    freezer.move_to("2026-11-04T21:00:00+00:00")
    attrs = {
        "date": "2026-11-01",
        "start": "2026-11-01T00:00:00+00:00",
        "end": "2026-11-02T00:00:00+00:00",
    }
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(ELEC_COST, "9.99", attrs),
                {"native_value": 9.99, "native_unit_of_measurement": "GBP"},
            )
        ],
    )
    fake = FakeKraken()
    rows = _half_hours(datetime(2026, 11, 3, tzinfo=UTC), 48, 0.25, 24.0)
    rows[5] = {
        **rows[5],
        "metaData": {"statistics": []},
    }  # so the new day's cost is unknown
    fake.readings["electricity"] = rows
    await _setup(hass, fake)
    await async_wait_recording_done(hass)

    # The new day wins, even though its cost is unknown: no stale restored cost
    cost = hass.states.get(ELEC_COST)
    assert cost.state == "unknown"
    assert cost.attributes["date"] == "2026-11-03"
