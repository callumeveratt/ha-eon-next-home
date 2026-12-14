"""Tests for the E.ON Next energy features (tariffs, rate entities, statistics import)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.eon_next_home.const import DOMAIN, STATISTICS_VERSION
from custom_components.eon_next_home.energy import _parse_tariff, statistic_id

ACCOUNT = "A-1234ABCD"


def _rate(start: str, end: str, value: float) -> dict:
    return {"validFrom": start, "validTo": end, "value": value}


TARIFFS = {
    "account": {
        "properties": [{"id": "42"}],
        "electricityAgreements": [
            {
                "validFrom": "2026-04-29T23:00:00+00:00",
                "validTo": "2027-04-29T23:00:00+00:00",
                "tariff": {
                    "__typename": "HalfHourlyTariff",
                    "displayName": "Next Drive Smart V6.5",
                    "productCode": "NEXT_DRIVE_SMART_V6_5",
                    "tariffCode": "E-TOU-NEXT_DRIVE_SMART_V6_5-E",
                    "standingCharge": 57.143,
                    "isExport": False,
                    "unitRates": [
                        _rate(
                            "2026-11-03T00:00:00+00:00",
                            "2026-11-03T06:00:00+00:00",
                            7.619,
                        ),
                        _rate(
                            "2026-11-03T06:00:00+00:00",
                            "2026-11-04T00:00:00+00:00",
                            24.355,
                        ),
                        _rate(
                            "2026-11-04T00:00:00+00:00",
                            "2026-11-04T06:00:00+00:00",
                            7.619,
                        ),
                        _rate(
                            "2026-11-04T06:00:00+00:00",
                            "2026-11-05T00:00:00+00:00",
                            24.355,
                        ),
                    ],
                },
            }
        ],
        "gasAgreements": [
            {
                "validFrom": "2026-04-29T23:00:00+00:00",
                "validTo": "2027-04-29T23:00:00+00:00",
                "tariff": {
                    "displayName": "Next Drive Smart V6.5",
                    "productCode": "NEXT_DRIVE_SMART_GAS_V6_5",
                    "tariffCode": "G-1R-NEXT_DRIVE_SMART_GAS_V6_5-E",
                    "standingCharge": 29.1123,
                    "isExport": False,
                    "unitRate": 6.28005,
                },
            }
        ],
    }
}

EV_DATA = {
    "registeredKrakenflexDevice": None,
    "vehicleChargingPreferences": None,
    "devices": [],
    "ocppConnection": None,
    "plannedDispatches": [],
}


def _half_hours(
    start: datetime, count: int, kwh: float, pence_per_kwh: float
) -> list[dict]:
    rows = []
    for i in range(count):
        s = start + timedelta(minutes=30 * i)
        rows.append(
            {
                "value": f"{kwh:.18f}",
                "startAt": s.isoformat(),
                "endAt": (s + timedelta(minutes=30)).isoformat(),
                "metaData": {
                    "statistics": [
                        {
                            "type": "STANDING_CHARGE_COST",
                            "costInclTax": {"estimatedAmount": "1.19048"},
                        },
                        {
                            "type": "CONSUMPTION_COST",
                            "costInclTax": {
                                "estimatedAmount": f"{kwh * pence_per_kwh}"
                            },
                        },
                    ]
                },
            }
        )
    return rows


# The account's balance and payments (account.py), in pence as Kraken gives them
ACCOUNT_BALANCE = {
    "account": {
        "balanceDetails": {"amountAsMinorUnits": 12345},
        "projectedBalance": -2500,
        "shouldReviewPayments": False,
        "canRenewTariff": True,
        "paymentAdequacy": {
            "suggestedDirectDebitAmount": 15000,
            "targetBalance": 0,
            "reviewedAt": "2026-11-20T09:00:00+00:00",
        },
        "paymentSchedules": {
            "edges": [
                {
                    "node": {
                        "scheduleType": "DIRECT_DEBIT",
                        "reason": "GENERAL_ACCOUNT_PAYMENT",
                        "paymentAmount": 14000,
                        "paymentFrequency": "Monthly",
                        "paymentFrequencyMultiplier": 1,
                        "paymentDay": 15,
                        "isVariablePaymentAmount": False,
                        "isPaymentHoliday": False,
                    }
                }
            ]
        },
    }
}


class FakeKraken:
    """Answers the integration's queries from canned data, paging like Kraken."""

    def __init__(self) -> None:
        self.readings = {"electricity": [], "gas": []}
        self.measurement_calls = 0
        # A tariff change part-way through the week-long chunk starting 13 Oct
        self.tariff_switch = datetime(2026, 10, 16, 23, tzinfo=UTC)

    async def query(self, _self, query: str, variables: dict | None = None) -> dict:
        variables = variables or {}
        if "GetEVData" in query:
            return EV_DATA
        if "GetTariffs" in query:
            return TARIFFS
        if "GetAccountBalance" in query:
            return ACCOUNT_BALANCE
        if "GetMeasurements" in query:
            self.measurement_calls += 1
            fuel = (
                "electricity"
                if "electricityFilters" in variables["filters"][0]
                else "gas"
            )
            start = dt_util.parse_datetime(variables["startAt"])
            end = dt_util.parse_datetime(variables["endAt"])
            rows = [
                r
                for r in self.readings[fuel]
                if start <= dt_util.parse_datetime(r["startAt"]) < end
            ]
            if end - start > timedelta(days=1) and start < self.tariff_switch < end:
                # ...and sometimes from any multi-day range across a tariff change
                rows = [{**r, "metaData": {"statistics": []}} for r in rows]
            elif end - start > timedelta(days=8):
                # Kraken drops cost data from long ranges once the tariff changes
                cutoff = start + timedelta(days=8)
                rows = [
                    {**r, "metaData": {"statistics": []}}
                    if dt_util.parse_datetime(r["startAt"]) >= cutoff
                    else r
                    for r in rows
                ]
            offset = int(variables["after"] or 0)
            page = rows[offset : offset + variables["first"]]
            more = offset + len(page) < len(rows)
            return {
                "property": {
                    "measurements": {
                        "pageInfo": {
                            "hasNextPage": more,
                            "endCursor": str(offset + len(page)) if more else None,
                        },
                        "edges": [{"node": r} for r in page],
                    }
                }
            }
        raise AssertionError(f"unexpected query: {query[:60]}")


def test_parse_tariff_time_of_use() -> None:
    """Half-hourly tariffs give windows in GBP; the off-peak rate is the cheapest."""
    tariff = _parse_tariff("electricity", TARIFFS["account"]["electricityAgreements"])
    assert tariff.tariff_type == "HalfHourlyTariff"
    assert tariff.standing_charge == pytest.approx(0.57143)
    assert tariff.is_time_of_use
    assert tariff.off_peak_rate == pytest.approx(0.07619)
    assert tariff.rate_at(datetime(2026, 11, 3, 5, 59, tzinfo=UTC)) == pytest.approx(
        0.07619
    )
    assert tariff.rate_at(datetime(2026, 11, 3, 6, 0, tzinfo=UTC)) == pytest.approx(
        0.24355
    )
    assert tariff.rate_at(datetime(2026, 11, 6, 0, 0, tzinfo=UTC)) is None


def test_parse_tariff_single_rate_and_export() -> None:
    """Gas has one rate; export agreements are ignored."""
    gas = _parse_tariff("gas", TARIFFS["account"]["gasAgreements"])
    assert not gas.is_time_of_use
    assert gas.off_peak_rate is None
    assert gas.rate_at(datetime(2026, 11, 3, 12, tzinfo=UTC)) == pytest.approx(
        0.0628005
    )
    assert (
        _parse_tariff("electricity", [{"tariff": {"isExport": True, "unitRate": 15}}])
        is None
    )
    assert _parse_tariff("gas", []) is None


async def _setup(hass: HomeAssistant, fake: FakeKraken) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ACCOUNT,
        data={
            "api_key": "sk_live_test",
            "token": "t",
            "token_expiry": int(time.time()) + 3600 * 24 * 365,
            "account_number": ACCOUNT,
        },
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _hourly(hass: HomeAssistant, stat_id: str) -> list[dict]:
    from homeassistant.components.recorder import get_instance

    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2020, 1, 1, tzinfo=UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"sum", "state"},
    )
    return rows.get(stat_id, [])


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108 - _no_sleep is defined below
async def test_entities_and_boundaries(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Rate sensors exist per fuel and flip exactly at the window boundary."""
    freezer.move_to("2026-11-03T05:50:00+00:00")
    fake = FakeKraken()
    await _setup(hass, fake)

    rate = hass.states.get("sensor.e_on_next_electricity_meter_current_rate")
    assert rate is not None, [s.entity_id for s in hass.states.async_all()]
    assert float(rate.state) == pytest.approx(0.07619)
    assert rate.attributes["unit_of_measurement"] == "GBP/kWh"
    assert rate.attributes["next_rate"] == pytest.approx(0.24355)
    assert rate.attributes["current_rate_ends"] == "2026-11-03T06:00:00+00:00"
    assert (
        hass.states.get("binary_sensor.e_on_next_electricity_meter_off_peak").state
        == "on"
    )
    assert float(
        hass.states.get("sensor.e_on_next_gas_meter_current_rate").state
    ) == pytest.approx(0.0628005)
    assert float(
        hass.states.get("sensor.e_on_next_electricity_meter_standing_charge").state
    ) == pytest.approx(0.57143)
    assert hass.states.get("binary_sensor.e_on_next_gas_meter_off_peak") is None

    freezer.move_to("2026-11-03T06:00:01+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert float(
        hass.states.get("sensor.e_on_next_electricity_meter_current_rate").state
    ) == pytest.approx(0.24355)
    assert (
        hass.states.get("binary_sensor.e_on_next_electricity_meter_off_peak").state
        == "off"
    )


async def _no_sleep(_seconds: float) -> None:
    """The frozen test clock never lets the pause between pages elapse."""


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108 - _no_sleep is defined below
async def test_a_cost_that_arrives_late_is_repaired_by_the_overlap(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An hour imported before E.ON priced it is fixed by the next import.

    Until then it counts the cost E.ON had given (none, for the unpriced
    half-hours); the 3-day overlap re-reads it, and the running total is
    rebuilt from before the overlap, so it comes out right once priced.
    """
    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    first_day = datetime(2026, 10, 7, tzinfo=UTC)
    fake.readings["electricity"] = _half_hours(first_day, 48 * 26, 0.25, 24.355)
    fake.readings["gas"] = _half_hours(first_day, 48 * 26, 0.5, 6.28005)
    # The last three half-hours of the latest day have no cost yet
    unpriced = fake.readings["electricity"][-3:]
    priced = [r["metaData"] for r in unpriced]
    for row in unpriced:
        row["metaData"] = {"statistics": []}
    entry = await _setup(hass, fake)
    await async_wait_recording_done(hass)

    cost_id = statistic_id(ACCOUNT, "electricity", "cost")
    per_half_hour = 0.25 * 0.24355
    cost = await _hourly(hass, cost_id)
    assert cost[-1]["sum"] == pytest.approx(per_half_hour * (48 * 26 - 3), rel=1e-6)
    assert cost[-1]["state"] == pytest.approx(0.0)
    assert cost[-2]["state"] == pytest.approx(per_half_hour, abs=1e-4)

    # A day later E.ON has priced them, and the next day has arrived
    for row, meta in zip(unpriced, priced, strict=True):
        row["metaData"] = meta
    fake.readings["electricity"] += _half_hours(
        first_day + timedelta(days=26), 48, 0.25, 24.355
    )
    freezer.move_to("2026-11-04T21:00:00+00:00")
    data = entry.runtime_data
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    cost = await _hourly(hass, cost_id)
    assert len(cost) == 24 * 27
    assert cost[24 * 26 - 1]["state"] == pytest.approx(2 * per_half_hour, abs=1e-4)
    assert cost[-1]["sum"] == pytest.approx(per_half_hour * 48 * 27, rel=1e-6)
    sums = [r["sum"] for r in cost]
    assert sums == sorted(sums)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108 - _no_sleep is defined below
async def test_statistics_backfill_and_overlap(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Backfill writes hourly sums; a later run with overlap neither double-counts nor breaks the sum."""
    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    # 3 days of electricity at 0.25 kWh/half-hour (1200+ rows, so more than one page)
    first_day = datetime(2026, 10, 7, tzinfo=UTC)
    fake.readings["electricity"] = _half_hours(first_day, 48 * 26, 0.25, 24.355)
    fake.readings["gas"] = _half_hours(first_day, 48 * 26, 0.5, 6.28005)
    entry = await _setup(hass, fake)
    await async_wait_recording_done(hass)

    elec_id = statistic_id(ACCOUNT, "electricity", "consumption")
    cost_id = statistic_id(ACCOUNT, "electricity", "cost")
    rows = await _hourly(hass, elec_id)
    assert len(rows) == 24 * 26
    assert rows[0]["state"] == pytest.approx(0.5)  # two half-hours per hour
    assert rows[-1]["sum"] == pytest.approx(0.25 * 48 * 26)
    cost = await _hourly(hass, cost_id)
    assert cost[-1]["sum"] == pytest.approx(0.25 * 48 * 26 * 0.24355, rel=1e-6)
    # The same, plus each half-hour's share of the 57.143p a day standing charge
    total_id = statistic_id(ACCOUNT, "electricity", "cost_with_standing_charge")
    total = await _hourly(hass, total_id)
    assert len(total) == 24 * 26
    assert total[0]["state"] == pytest.approx(
        2 * (0.25 * 0.24355 + 0.0119048), abs=1e-4
    )
    assert total[-1]["sum"] == pytest.approx(
        48 * 26 * (0.25 * 0.24355 + 0.0119048), rel=1e-6
    )
    gas_total = await _hourly(
        hass, statistic_id(ACCOUNT, "gas", "cost_with_standing_charge")
    )
    assert gas_total[-1]["sum"] == pytest.approx(
        48 * 26 * (0.5 * 0.0628005 + 0.0119048), rel=1e-6
    )
    gas = await _hourly(hass, statistic_id(ACCOUNT, "gas", "consumption"))
    assert gas[-1]["sum"] == pytest.approx(0.5 * 48 * 26)

    readings_up_to = hass.states.get(
        "sensor.e_on_next_electricity_meter_readings_up_to"
    )
    assert readings_up_to.state == "2026-11-02T00:00:00+00:00"

    # Next day: one more day arrives and an earlier half-hour is corrected upward
    last_day = first_day + timedelta(days=26)
    fake.readings["electricity"] += _half_hours(last_day, 48, 0.25, 24.355)
    corrected = fake.readings["electricity"][48 * 25]  # inside the 3-day overlap
    corrected["value"] = f"{0.75:.18f}"
    freezer.move_to("2026-11-04T21:00:00+00:00")
    data = entry.runtime_data
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        calls_before = fake.measurement_calls
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    # Per fuel: one query for the first reading, then one week-long chunk, not a backfill
    assert fake.measurement_calls - calls_before == 4

    rows = await _hourly(hass, elec_id)
    assert len(rows) == 24 * 27
    assert rows[-1]["sum"] == pytest.approx(0.25 * 48 * 27 + 0.5)
    sums = [r["sum"] for r in rows]
    assert sums == sorted(sums)  # never decreases across the re-imported boundary
    # The total carries on from before the overlap too, rather than restarting
    total = await _hourly(hass, total_id)
    assert len(total) == 24 * 27
    assert total[-1]["sum"] == pytest.approx(
        48 * 27 * (0.25 * 0.24355 + 0.0119048), rel=1e-6
    )
    assert (
        hass.states.get("sensor.e_on_next_electricity_meter_readings_up_to").state
        == "2026-11-03T00:00:00+00:00"
    )


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108 - _no_sleep is defined below
async def test_full_reimport_after_upgrade(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An entry from an older statistics version re-imports everything once, without reloading."""
    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    first_day = datetime(2026, 10, 7, tzinfo=UTC)
    fake.readings["electricity"] = _half_hours(first_day, 48 * 26, 0.25, 24.355)
    entry = await _setup(hass, fake)
    await async_wait_recording_done(hass)
    assert entry.data["statistics_version"] == STATISTICS_VERSION
    data = entry.runtime_data

    # Pretend this entry was imported by 1.3.0, with a stale cost
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "statistics_version": 1}
    )
    await hass.async_block_till_done()
    assert entry.runtime_data is data  # a data change doesn't reload
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        calls_before = fake.measurement_calls
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    assert fake.measurement_calls - calls_before > 4  # walked the whole history again
    assert entry.data["statistics_version"] == STATISTICS_VERSION
    cost = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "cost"))
    assert len(cost) == 24 * 26
    assert cost[-1]["sum"] == pytest.approx(0.25 * 48 * 26 * 0.24355, rel=1e-6)
    total = await _hourly(
        hass, statistic_id(ACCOUNT, "electricity", "cost_with_standing_charge")
    )
    assert len(total) == 24 * 26
    assert total[-1]["sum"] == pytest.approx(
        48 * 26 * (0.25 * 0.24355 + 0.0119048), rel=1e-6
    )


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108 - _no_sleep is defined below
async def test_failed_reimport_resumes(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A full re-import that fails part-way carries on from where it stopped next time."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    first_day = datetime(2026, 10, 7, tzinfo=UTC)
    fake.readings["electricity"] = _half_hours(first_day, 48 * 26, 0.25, 24.355)
    entry = await _setup(hass, fake)
    await async_wait_recording_done(hass)
    data = entry.runtime_data
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "statistics_version": 1}
    )

    fail_on = {"armed": True}
    real_query = fake.query

    async def flaky(self, query, variables=None):
        # Fail the first request for week 2 (14 Oct onwards), once week 1 is saved.
        # Keyed on the date, not a call count, so it survives changes to how
        # many requests the first-reading probe makes.
        if (
            fail_on["armed"]
            and "GetMeasurements" in query
            and variables["first"] > 1
            and dt_util.parse_datetime(variables["startAt"])
            >= datetime(2026, 10, 14, tzinfo=UTC)
        ):
            fake.measurement_calls += 1
            raise UpdateFailed("E.ON Next API error 403: Forbidden")
        return await real_query(self, query, variables)

    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: flaky(self, q, v),
    ):
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    assert not data.consumption.last_update_success
    assert entry.data["statistics_version"] == 1
    assert entry.data["backfill_progress"] == {
        "statistics_version": STATISTICS_VERSION,
        "electricity": "2026-10-14T00:00:00+00:00",
    }

    # Next run picks up at week 2 instead of starting again
    fail_on["armed"] = False
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: flaky(self, q, v),
    ):
        calls_before = fake.measurement_calls
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    assert data.consumption.last_update_success
    assert entry.data["statistics_version"] == STATISTICS_VERSION
    assert "backfill_progress" not in entry.data

    # The resumed probe starts at 14 Oct, so week 1 is not fetched again
    calls = fake.measurement_calls - calls_before
    # Electricity: probe, week 2 plus its day-by-day re-fetch (tariff change), weeks 3 and 4.
    # Gas has no readings, so its probe walks all 730 days in 30-day windows (25 queries).
    # A fresh full import would also fetch week 1.
    assert calls == 1 + (1 + 7) + 1 + 1 + 25
    rows = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "consumption"))
    assert len(rows) == 24 * 26
    sums = [r["sum"] for r in rows]
    assert sums == sorted(sums)
    assert rows[-1]["sum"] == pytest.approx(0.25 * 48 * 26)
    cost = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "cost"))
    assert cost[-1]["sum"] == pytest.approx(0.25 * 48 * 26 * 0.24355, rel=1e-6)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_readings_stale_sensor(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Off while readings are fresh; on the moment the latest is 96 hours old, even if imports fail."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    # Electricity up to 2 Nov 00:00 (a normal lag); no gas readings at all
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 10, 30, tzinfo=UTC), 48 * 3, 0.25, 24.355
    )
    entry = await _setup(hass, fake)
    elec = "binary_sensor.e_on_next_electricity_meter_readings_stale"
    # Days pass in this test, so every coordinator polls: keep E.ON faked throughout
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        state = hass.states.get(elec)
        assert state.state == "off"
        assert state.attributes["device_class"] == "problem"
        assert state.attributes["readings_up_to"] == "2026-11-02T00:00:00+00:00"
        assert state.attributes["stale_after_hours"] == 96
        assert state.attributes["last_import_succeeded"] is True
        # Gas is supplied (it has a tariff) but E.ON has never sent a reading
        assert (
            hass.states.get("binary_sensor.e_on_next_gas_meter_readings_stale").state
            == "unknown"
        )

        # E.ON goes quiet and the next import fails: still available, still judged on the last reading
        data = entry.runtime_data
        with patch.object(
            type(data.consumption),
            "_async_import_fuel",
            side_effect=UpdateFailed("down"),
        ):
            await data.consumption.async_refresh()
            await hass.async_block_till_done()
        state = hass.states.get(elec)
        assert state.state == "off"
        assert state.attributes["last_import_succeeded"] is False

        # A rate limit is ridden out (the coordinator still counts as updated),
        # but the import did fail, and the attribute says so
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(elec).attributes["last_import_succeeded"] is True
        with patch.object(
            type(data.consumption),
            "_async_import_fuel",
            side_effect=UpdateFailed(
                "GraphQL errors: Too many requests. (Please try again later.)"
            ),
        ):
            await data.consumption.async_refresh()
            await hass.async_block_till_done()
        assert data.consumption.last_update_success
        state = hass.states.get(elec)
        assert state.state == "off"
        assert state.attributes["last_import_succeeded"] is False

        # One second before 96 hours: still off. At 96 hours the timer turns it on with no import
        freezer.move_to("2026-11-05T23:59:59+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(elec).state == "off"
        freezer.move_to("2026-11-06T00:00:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(elec).state == "on"

        # New readings arrive: back off
        fake.readings["electricity"] += _half_hours(
            datetime(2026, 11, 2, tzinfo=UTC), 48 * 3, 0.25, 24.355
        )
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
        state = hass.states.get(elec)
        assert state.state == "off"
        assert state.attributes["readings_up_to"] == "2026-11-05T00:00:00+00:00"
        assert state.attributes["last_import_succeeded"] is True
