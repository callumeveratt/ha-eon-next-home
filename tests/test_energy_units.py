"""Focused tests for energy.py, written to kill the mutants mutmut found surviving.

test_energy.py drives the whole integration end to end. These tests isolate one
function at a time, so a wrong boundary, argument, key name or rounding shows up
as a failing test rather than slipping through.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from test_energy import ACCOUNT, FakeKraken, _half_hours, _hourly, _no_sleep, _setup

from custom_components.eon_next_home import energy
from custom_components.eon_next_home.const import (
    CONF_BACKFILL_PROGRESS,
    CONF_STATISTICS_VERSION,
    CONSUMPTION_CHECK_INTERVAL,
    CONSUMPTION_RETRY_INTERVAL,
    CONSUMPTION_STALE_CHECK_INTERVAL,
    DOMAIN,
    MEASUREMENT_FILTERS,
    MEASUREMENTS_PAGE_SIZE,
    QUERY_MEASUREMENTS,
    QUERY_TARIFFS,
    STATISTICS_VERSION,
    TARIFF_SCAN_INTERVAL,
)
from custom_components.eon_next_home.energy import (
    EonNextConsumptionCoordinator,
    EonNextTariffCoordinator,
    FuelTariff,
    RateWindow,
    Reading,
    _floor_hour,
    _is_gateway_timeout,
    _metadata,
    _parse_reading,
    _parse_tariff,
    _pence_to_pounds,
    statistic_id,
)

T0 = datetime(2026, 10, 1, tzinfo=UTC)
UTCNOW = "homeassistant.util.dt.utcnow"


def _just_imported(coord) -> None:
    """Every fuel imported now (utcnow as patched)."""
    coord._last_import = dict.fromkeys(coord.fuels, dt_util.utcnow())


@pytest.fixture
async def london(hass: HomeAssistant) -> None:
    """E.ON's days are UK days; in December UTC midnight is UK midnight."""
    await hass.config.async_set_time_zone("Europe/London")


# ── Helpers ────────────────────────────────────────────────────────────────────


def _timeout(status: int = 504) -> UpdateFailed:
    """An UpdateFailed caused by E.ON's gateway giving up, as the coordinator raises it."""
    err = UpdateFailed(f"E.ON Next API error {status}")
    err.__cause__ = aiohttp.ClientResponseError(MagicMock(), (), status=status)
    return err


def _reading(start: datetime, kwh: float = 1.0, cost: float | None = None) -> Reading:
    return Reading(start, start + timedelta(minutes=30), kwh, cost)


def _node(start: datetime, value: float = 1.0, pence: float | None = 10.0) -> dict:
    stats = []
    if pence is not None:
        stats.append(
            {"type": "CONSUMPTION_COST", "costInclTax": {"estimatedAmount": str(pence)}}
        )
    return {
        "value": str(value),
        "startAt": start.isoformat(),
        "endAt": (start + timedelta(minutes=30)).isoformat(),
        "metaData": {"statistics": stats},
    }


def _ev(return_value=None, side_effect=None) -> MagicMock:
    ev = MagicMock()
    ev.account_number = ACCOUNT
    ev.async_graphql_query = AsyncMock(
        return_value=return_value, side_effect=side_effect
    )
    return ev


def _tariff_coordinator(hass: HomeAssistant, ev=None) -> EonNextTariffCoordinator:
    return EonNextTariffCoordinator(hass, ev or _ev())


def _entry(hass: HomeAssistant, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=ACCOUNT, data={"account_number": ACCOUNT, **data}
    )
    entry.add_to_hass(hass)
    return entry


def _consumption(
    hass: HomeAssistant,
    ev=None,
    entry=None,
    property_ids=("42",),
    tariffs_data=None,
) -> EonNextConsumptionCoordinator:
    tariffs = SimpleNamespace(
        data={"electricity": object(), "gas": None}
        if tariffs_data is None
        else tariffs_data,
        property_ids=list(property_ids),
        device_info={"identifiers": {(DOMAIN, "x")}},
    )
    return EonNextConsumptionCoordinator(
        hass, entry or _entry(hass), ev or _ev(), tariffs
    )


def _guard(calls: list, limit: int = 100) -> None:
    """Fail fast if a loop under test runs away (a mutant can make one infinite)."""
    assert len(calls) < limit, "runaway loop"


@pytest.fixture
def sleeps(hass: HomeAssistant):
    """Replace asyncio.sleep inside energy.py with a recorder of requested pauses."""
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        _guard(recorded, 1000)

    with patch("custom_components.eon_next_home.energy.asyncio.sleep", fake_sleep):
        yield recorded


# ── Pure helpers ───────────────────────────────────────────────────────────────


def test_upcoming_excludes_a_window_that_ends_exactly_now() -> None:
    ended = RateWindow(T0, T0 + timedelta(hours=1), 0.1)
    current = RateWindow(T0 + timedelta(hours=1), T0 + timedelta(hours=2), 0.2)
    tariff = FuelTariff(
        "electricity", "", None, None, None, None, windows=[ended, current]
    )
    assert tariff.upcoming(T0 + timedelta(hours=1)) == [current]


def test_pence_to_pounds_keeps_seven_decimals() -> None:
    assert _pence_to_pounds(6.28005) == 0.0628005
    assert _pence_to_pounds(1.234567) == 0.0123457
    assert _pence_to_pounds(None) is None
    assert _pence_to_pounds(0) == 0.0


def test_floor_hour_clears_minutes_seconds_and_microseconds() -> None:
    assert _floor_hour(
        datetime(2026, 10, 1, 5, 45, 59, 123456, tzinfo=UTC)
    ) == datetime(2026, 10, 1, 5, tzinfo=UTC)


def test_metadata_describes_a_cumulative_statistic() -> None:
    assert _metadata("eon_next_home:a_gas_cost", "E.ON Next Gas Cost", "GBP", None) == {
        "mean_type": StatisticMeanType.NONE,
        "has_sum": True,
        "name": "E.ON Next Gas Cost",
        "source": DOMAIN,
        "statistic_id": "eon_next_home:a_gas_cost",
        "unit_class": None,
        "unit_of_measurement": "GBP",
    }
    assert _metadata("i", "n", "kWh", "energy")["unit_class"] == "energy"


def test_statistic_id_lowercases_and_replaces_dashes() -> None:
    assert (
        statistic_id("A-1234-ABCD", "gas", "cost")
        == "eon_next_home:a_1234_abcd_gas_cost"
    )


def test_is_gateway_timeout() -> None:
    assert _is_gateway_timeout(_timeout(502))
    assert _is_gateway_timeout(_timeout(503))
    assert _is_gateway_timeout(_timeout(504))
    assert not _is_gateway_timeout(_timeout(400))
    assert not _is_gateway_timeout(_timeout(500))
    assert not _is_gateway_timeout(UpdateFailed("no cause"))
    other = UpdateFailed("other")
    other.__cause__ = ValueError("not an HTTP error")
    assert not _is_gateway_timeout(other)


# ── _parse_tariff ──────────────────────────────────────────────────────────────


def test_parse_tariff_copies_identifying_fields() -> None:
    agreements = [
        {
            "tariff": {
                "displayName": "Flex",
                "productCode": "PROD",
                "tariffCode": "TCODE",
                "standingCharge": 50,
                "unitRate": 10.5,
                "isExport": False,
            }
        }
    ]
    gas = _parse_tariff("gas", agreements)
    assert (gas.fuel, gas.display_name, gas.product_code, gas.tariff_code) == (
        "gas",
        "Flex",
        "PROD",
        "TCODE",
    )
    assert gas.standing_charge == 0.5
    assert gas.unit_rate == 0.105
    assert _parse_tariff("electricity", agreements).fuel == "electricity"


def test_parse_tariff_type_defaults_by_fuel_but_prefers_what_the_api_says() -> None:
    plain = [{"tariff": {"unitRate": 10}}]
    assert _parse_tariff("gas", plain).tariff_type == "GasTariffType"
    assert _parse_tariff("electricity", plain).tariff_type == ""
    typed = [{"tariff": {"__typename": "HalfHourlyTariff", "unitRate": 10}}]
    assert _parse_tariff("gas", typed).tariff_type == "HalfHourlyTariff"


def test_parse_tariff_skips_incomplete_rate_windows_but_keeps_a_zero_rate() -> None:
    start, end = "2026-11-03T00:00:00+00:00", "2026-11-03T06:00:00+00:00"
    agreements = [
        {
            "tariff": {
                "unitRates": [
                    {"validFrom": start, "validTo": None, "value": 1},  # no end
                    {"validFrom": None, "validTo": end, "value": 1},  # no start
                    {"validFrom": start, "validTo": end, "value": None},  # no value
                    {
                        "validFrom": start,
                        "validTo": end,
                        "value": 0,
                    },  # free electricity is valid
                ]
            }
        }
    ]
    windows = _parse_tariff("electricity", agreements).windows
    assert [w.rate for w in windows] == [0.0]


def test_parse_tariff_warns_only_when_no_rate_can_be_worked_out(caplog) -> None:
    window = {
        "validFrom": "2026-11-03T00:00:00+00:00",
        "validTo": "2026-11-03T06:00:00+00:00",
        "value": 5,
    }
    with caplog.at_level(logging.WARNING, logger=energy.__name__):
        _parse_tariff("electricity", [{"tariff": {"unitRate": 10}}])
        _parse_tariff("electricity", [{"tariff": {"unitRates": [window]}}])
        assert caplog.text == ""

        _parse_tariff(
            "electricity",
            [{"tariff": {"__typename": "DayNightTariff", "tariffCode": "E-2R-X"}}],
        )
    assert caplog.messages == [
        "E.ON Next electricity tariff E-2R-X (DayNightTariff) isn't supported for rate sensors yet"
    ]


# ── _parse_reading ─────────────────────────────────────────────────────────────


def test_parse_reading_needs_start_end_and_value() -> None:
    good = _node(T0, value=0.5, pence=20)
    parsed = _parse_reading(good)
    assert parsed == Reading(T0, T0 + timedelta(minutes=30), 0.5, pytest.approx(0.2))

    assert _parse_reading({**good, "startAt": None}) is None
    assert _parse_reading({**good, "endAt": None}) is None
    assert _parse_reading({**good, "value": None}) is None
    assert _parse_reading({}) is None


def test_parse_reading_cost_is_the_consumption_cost_in_pounds_or_none() -> None:
    assert _parse_reading(_node(T0, pence=None)).cost is None
    only_standing = _node(T0, pence=None)
    only_standing["metaData"]["statistics"].append(
        {"type": "STANDING_CHARGE_COST", "costInclTax": {"estimatedAmount": "99"}}
    )
    assert _parse_reading(only_standing).cost is None
    assert _parse_reading({**_node(T0), "metaData": None}).cost is None


# ── Tariff coordinator ─────────────────────────────────────────────────────────


async def test_tariff_coordinator_setup(hass: HomeAssistant) -> None:
    coord = _tariff_coordinator(hass)
    assert coord.name == f"{DOMAIN}_tariffs"
    assert coord.update_interval == timedelta(minutes=TARIFF_SCAN_INTERVAL)
    assert coord.account_number == ACCOUNT
    assert coord.property_ids == []


async def test_tariff_update_queries_the_account_and_parses_each_fuel(
    hass: HomeAssistant,
) -> None:
    ev = _ev(
        {
            "account": {
                "properties": [{"id": "42"}, {"id": None}, {}],
                "electricityAgreements": [{"tariff": {"unitRate": 10}}],
                "gasAgreements": [{"tariff": {"unitRate": 5}}],
            }
        }
    )
    coord = _tariff_coordinator(hass, ev)
    result = await coord._async_update_data()

    ev.async_graphql_query.assert_awaited_once_with(
        QUERY_TARIFFS, {"accountNumber": ACCOUNT}
    )
    assert coord.property_ids == ["42"]
    assert result["electricity"].fuel == "electricity"
    assert result["electricity"].unit_rate == 0.1
    assert result["gas"].fuel == "gas"
    assert result["gas"].unit_rate == 0.05


async def test_tariff_update_copes_with_an_empty_account(hass: HomeAssistant) -> None:
    coord = _tariff_coordinator(hass, _ev({"account": None}))
    assert await coord._async_update_data() == {"electricity": None, "gas": None}
    assert coord.property_ids == []


# ── Consumption coordinator: construction and update bookkeeping ───────────────


async def test_consumption_coordinator_setup(hass: HomeAssistant) -> None:
    coord = _consumption(hass)
    assert coord.name == f"{DOMAIN}_consumption"
    assert coord.update_interval == timedelta(minutes=CONSUMPTION_CHECK_INTERVAL)
    assert coord.account_number == ACCOUNT


async def test_fuels_are_those_with_a_tariff(hass: HomeAssistant) -> None:
    both = _consumption(hass, tariffs_data={"electricity": object(), "gas": object()})
    assert both.fuels == ["electricity", "gas"]
    assert _consumption(
        hass, tariffs_data={"electricity": None, "gas": object()}
    ).fuels == ["gas"]
    assert _consumption(hass, tariffs_data={}).fuels == []


async def test_update_imports_each_fuel_and_leaves_a_current_entry_alone(
    hass: HomeAssistant, london
) -> None:
    entry = _entry(hass, **{CONF_STATISTICS_VERSION: STATISTICS_VERSION})
    coord = _consumption(
        hass, entry=entry, tariffs_data={"electricity": object(), "gas": object()}
    )
    # Electricity up to midnight; gas an hour into the next day
    latest = {"electricity": TODAY, "gas": TODAY + timedelta(hours=1)}
    coord._async_import_fuel = AsyncMock(side_effect=lambda fuel, full: latest[fuel])
    before = dict(entry.data)

    with patch(UTCNOW, return_value=TODAY + timedelta(hours=13)):
        assert await coord._async_update_data() == latest

    assert coord._async_import_fuel.await_args_list == [
        call("electricity", False),
        call("gas", False),
    ]
    # Both are due when 10 Dec ends plus 12 hours: noon on the 11th
    assert coord.update_interval == timedelta(hours=23)
    assert dict(entry.data) == before


def _two_fuels(hass: HomeAssistant, **data) -> EonNextConsumptionCoordinator:
    entry = _entry(hass, **{CONF_STATISTICS_VERSION: STATISTICS_VERSION, **data})
    return _consumption(
        hass, entry=entry, tariffs_data={"electricity": object(), "gas": object()}
    )


async def test_only_the_fuel_that_is_due_is_imported(hass: HomeAssistant, london):
    # Both imported at 13:00 on the 10th: electricity has the 9th, gas is a day
    # behind. Two hours on, only gas is due, so electricity isn't fetched again
    coord = _two_fuels(hass)
    readings = {"electricity": TODAY, "gas": TODAY - timedelta(days=1)}
    coord._async_import_fuel = AsyncMock(side_effect=lambda fuel, full: readings[fuel])
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=13)):
        coord.data = await coord._async_update_data()
    assert coord.update_interval == timedelta(minutes=CONSUMPTION_CHECK_INTERVAL)

    coord._async_import_fuel.reset_mock()
    readings["gas"] = TODAY  # gas's day has arrived
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=15)):
        assert await coord._async_update_data() == readings
    assert coord._async_import_fuel.await_args_list == [call("gas", False)]
    # Both now due at noon on the 11th, 21 hours away
    assert coord.update_interval == timedelta(hours=21)


async def test_a_fuel_due_within_a_minute_is_imported_too(hass, london) -> None:
    # The scheduled run can start a moment early
    coord = _two_fuels(hass)
    readings = {"electricity": TODAY, "gas": TODAY - timedelta(days=1)}
    coord._async_import_fuel = AsyncMock(side_effect=lambda fuel, full: readings[fuel])
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=13)):
        coord.data = await coord._async_update_data()
    coord._async_import_fuel.reset_mock()
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=14, minutes=59)):
        await coord._async_update_data()
    assert coord._async_import_fuel.await_args_list == [call("gas", False)]

    coord._async_import_fuel.reset_mock()
    # Two minutes early is a refresh asked for outside the schedule: all of them
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=16, minutes=57)):
        await coord._async_update_data()
    assert coord._async_import_fuel.await_args_list == [
        call("electricity", False),
        call("gas", False),
    ]


async def test_a_retry_imports_only_the_fuel_that_failed(hass, london) -> None:
    coord = _two_fuels(hass)
    readings = {"electricity": TODAY, "gas": TODAY}

    async def gas_fails(fuel, full):
        if fuel == "gas":
            raise UpdateFailed("E.ON Next API error 500")
        return readings[fuel]

    coord._async_import_fuel = AsyncMock(side_effect=gas_fails)
    with (
        patch(UTCNOW, return_value=TODAY + timedelta(hours=13)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()
    assert coord.update_interval == timedelta(minutes=CONSUMPTION_RETRY_INTERVAL)

    coord._async_import_fuel = AsyncMock(side_effect=lambda fuel, full: readings[fuel])
    coord.data = {"electricity": TODAY, "gas": None}
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=14)):
        await coord._async_update_data()
    assert coord._async_import_fuel.await_args_list == [call("gas", False)]


async def test_a_full_import_fetches_every_fuel(hass, london) -> None:
    coord = _two_fuels(hass)
    readings = {"electricity": TODAY, "gas": TODAY}
    coord._async_import_fuel = AsyncMock(side_effect=lambda fuel, full: readings[fuel])
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=13)):
        coord.data = await coord._async_update_data()
    # Then a new statistics version wants everything again, though none is due
    hass.config_entries.async_update_entry(
        coord._entry, data={**coord._entry.data, CONF_STATISTICS_VERSION: 1}
    )
    coord._async_import_fuel.reset_mock()
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=14)):
        await coord._async_update_data()
    assert coord._async_import_fuel.await_args_list == [
        call("electricity", True),
        call("gas", True),
    ]


@pytest.mark.parametrize(
    "progress", [{"electricity": "2026-10-14T00:00:00+00:00"}, None]
)
@pytest.mark.parametrize("old_version", [1, None])
async def test_full_import_records_the_new_version_and_clears_progress(
    hass: HomeAssistant, old_version, progress
) -> None:
    data = {}
    if old_version is not None:
        data[CONF_STATISTICS_VERSION] = old_version
    if progress is not None:
        data[CONF_BACKFILL_PROGRESS] = progress
    entry = _entry(hass, **data)
    coord = _consumption(hass, entry=entry)
    coord._async_import_fuel = AsyncMock(return_value=T0)

    await coord._async_update_data()

    coord._async_import_fuel.assert_awaited_once_with("electricity", True)
    assert entry.data[CONF_STATISTICS_VERSION] == STATISTICS_VERSION
    assert CONF_BACKFILL_PROGRESS not in entry.data
    assert entry.data["account_number"] == ACCOUNT


async def test_a_failed_import_retries_soon_and_the_next_success_waits_till_due(
    hass: HomeAssistant, london
) -> None:
    entry = _entry(hass, **{CONF_STATISTICS_VERSION: STATISTICS_VERSION})
    coord = _consumption(hass, entry=entry)
    coord._async_import_fuel = AsyncMock(side_effect=UpdateFailed("boom"))

    with pytest.raises(UpdateFailed, match="boom"):
        await coord._async_update_data()
    assert coord.update_interval == timedelta(minutes=CONSUMPTION_RETRY_INTERVAL)

    coord._async_import_fuel = AsyncMock(return_value=TODAY)
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=13)):
        await coord._async_update_data()
    assert coord.update_interval == timedelta(hours=23)


# Readings up to midnight at the start of 10 Dec, so the next day's are due at
# noon on 11 Dec
TODAY = datetime(2026, 12, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    ("hours", "latest", "interval"),
    [
        # Both fuels have yesterday's readings: wait until the first is due
        (13, {"electricity": TODAY, "gas": TODAY}, timedelta(hours=23)),
        # Gas reaches only 23:00 on the 9th: the rest of that day was due at noon
        (
            13,
            {"electricity": TODAY, "gas": TODAY - timedelta(hours=1)},
            timedelta(minutes=CONSUMPTION_CHECK_INTERVAL),
        ),
        # Gas is still to come for the day before, so it's looked for again soon
        (
            13,
            {"electricity": TODAY, "gas": TODAY - timedelta(days=1)},
            timedelta(minutes=CONSUMPTION_CHECK_INTERVAL),
        ),
        # Due right now counts as due
        (
            12,
            {"electricity": TODAY - timedelta(days=1), "gas": TODAY},
            timedelta(minutes=CONSUMPTION_CHECK_INTERVAL),
        ),
        # Due in half an hour: checked then, not two hours from now
        (
            11.5,
            {"electricity": TODAY - timedelta(days=1), "gas": TODAY},
            timedelta(minutes=30),
        ),
        # Stale gas is checked less often, but electricity still gets its turn
        (
            13,
            {"electricity": TODAY, "gas": TODAY - timedelta(days=9)},
            timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL),
        ),
        (
            13,
            {
                "electricity": TODAY - timedelta(days=1),
                "gas": TODAY - timedelta(days=9),
            },
            timedelta(minutes=CONSUMPTION_CHECK_INTERVAL),
        ),
        # A fuel with no readings yet is treated like a stale one
        (
            13,
            {"electricity": TODAY, "gas": None},
            timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL),
        ),
        (
            13,
            {"electricity": TODAY},
            timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL),
        ),
        # Exactly READINGS_STALE_HOURS old is not yet stale
        (
            0,
            {"electricity": TODAY, "gas": TODAY - timedelta(hours=96)},
            timedelta(minutes=CONSUMPTION_CHECK_INTERVAL),
        ),
        (
            0,
            {
                "electricity": TODAY,
                "gas": TODAY - timedelta(hours=96, microseconds=1),
            },
            timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL),
        ),
    ],
)
async def test_next_import_is_when_readings_are_due(
    hass: HomeAssistant, london, hours, latest, interval
) -> None:
    coord = _consumption(hass, tariffs_data={"electricity": object(), "gas": object()})
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=hours)):
        _just_imported(coord)
        assert coord._next_check(latest) == interval


@pytest.mark.parametrize(
    ("hours", "interval"),
    [
        # Readings reach only 14:00 on 9 Dec: the rest of that day is due at
        # noon on the 10th, like any other day, not 36 hours after 14:00
        (1, timedelta(hours=11)),
        (13, timedelta(minutes=CONSUMPTION_CHECK_INTERVAL)),
    ],
)
async def test_a_part_day_waits_only_for_the_rest_of_that_day(
    hass: HomeAssistant, london, hours, interval
) -> None:
    coord = _consumption(hass, tariffs_data={"electricity": object()})
    latest = {"electricity": TODAY - timedelta(hours=10)}
    with patch(UTCNOW, return_value=TODAY + timedelta(hours=hours)):
        _just_imported(coord)
        assert coord._next_check(latest) == interval


async def test_the_day_the_clocks_go_back_is_25_hours(
    hass: HomeAssistant, london
) -> None:
    # Readings up to midnight starting 25 Oct 2026 (23:00 UTC the day before):
    # that day ends at midnight GMT, 25 hours later, so its readings are due
    # at noon on the 26th, 37 hours on, not 36
    coord = _consumption(hass, tariffs_data={"electricity": object()})
    up_to = datetime(2026, 10, 24, 23, tzinfo=UTC)
    with patch(UTCNOW, return_value=up_to + timedelta(hours=13)):
        _just_imported(coord)
        assert coord._next_check({"electricity": up_to}) == timedelta(hours=24)


async def test_with_no_fuels_the_next_import_is_a_while_off(
    hass: HomeAssistant,
) -> None:
    coord = _consumption(hass, tariffs_data={})
    assert coord._next_check({}) == timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL)


async def test_saving_backfill_progress_keeps_the_other_fuels_progress(
    hass: HomeAssistant,
) -> None:
    entry = _entry(
        hass, **{CONF_BACKFILL_PROGRESS: {"gas": "2026-10-01T00:00:00+00:00"}}
    )
    coord = _consumption(hass, entry=entry)

    coord._save_backfill_progress("electricity", datetime(2026, 10, 14, 5, tzinfo=UTC))

    assert entry.data[CONF_BACKFILL_PROGRESS] == {
        "gas": "2026-10-01T00:00:00+00:00",
        "electricity": "2026-10-14T05:00:00+00:00",
    }
    assert entry.data["account_number"] == ACCOUNT


# ── _write_statistics ──────────────────────────────────────────────────────────


async def test_write_statistics_sums_hourly_and_rounds(
    hass: HomeAssistant, caplog
) -> None:
    coord = _consumption(hass)
    h0, h1 = datetime(2026, 10, 1, 0, tzinfo=UTC), datetime(2026, 10, 1, 1, tzinfo=UTC)
    readings = [
        _reading(h1, kwh=0.1234567, cost=None),  # out of order, and uncosted
        _reading(h0 + timedelta(minutes=30), kwh=0.1234567, cost=0.0123456),
        _reading(h0, kwh=0.1234567, cost=0.0123456),
    ]
    sums = {"c": 10.0, "p": 5.0}

    with (
        caplog.at_level(logging.DEBUG, logger=energy.__name__),
        patch.object(energy, "async_add_external_statistics") as add,
    ):
        coord._write_statistics("gas", readings, sums, "c", "p")

    assert (
        "Imported 2 hours of E.ON Next gas readings from 2026-10-01 00:00:00+00:00"
        in caplog.messages
    )

    (kwh_call, cost_call) = add.call_args_list
    assert kwh_call.args[0] is hass
    assert kwh_call.args[1] == _metadata(
        "c", "E.ON Next Gas Consumption", UnitOfEnergy.KILO_WATT_HOUR, "energy"
    )
    assert kwh_call.args[2] == [
        {"start": h0, "state": 0.247, "sum": 10.247},
        {"start": h1, "state": 0.123, "sum": 10.37},
    ]
    assert cost_call.args[0] is hass
    assert cost_call.args[1] == _metadata("p", "E.ON Next Gas Cost", "GBP", None)
    assert cost_call.args[2] == [
        {"start": h0, "state": 0.0247, "sum": 5.0247},
        {
            "start": h1,
            "state": 0.0,
            "sum": 5.0247,
        },  # no cost for this hour adds nothing
    ]
    assert sums == {"c": pytest.approx(10.3703701), "p": pytest.approx(5.0246912)}


# ── _async_query_measurements ──────────────────────────────────────────────────


def _pages(*pages: dict):
    """An ev side effect serving the pages in order, failing if over-asked."""
    served = iter(pages)

    async def side_effect(query, variables=None):
        try:
            return next(served)
        except StopIteration:
            raise AssertionError("asked for more pages than expected") from None

    return side_effect


def _page(nodes, has_next=False, cursor=None) -> dict:
    return {
        "property": {
            "measurements": {
                "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                "edges": [{"node": n} for n in nodes],
            }
        }
    }


async def test_query_measurements_follows_pages_and_sends_the_right_variables(
    hass: HomeAssistant,
) -> None:
    start, end = T0, T0 + timedelta(days=1)
    n = [_node(T0 + timedelta(minutes=30 * i)) for i in range(4)]
    n_bad = {**_node(T0), "value": None}
    ev = _ev(
        side_effect=_pages(
            _page([*n[:2], n_bad], True, "c1"), _page(n[2:3], True, "c2"), _page(n[3:])
        )
    )
    coord = _consumption(hass, ev)

    readings = await coord._async_query_measurements("42", "gas", start, end, 50)

    assert [r.start for r in readings] == [
        T0 + timedelta(minutes=30 * i) for i in range(4)
    ]
    base = {
        "propertyId": "42",
        "startAt": start.isoformat(),
        "endAt": end.isoformat(),
        "filters": [MEASUREMENT_FILTERS["gas"]],
        "first": 50,
    }
    assert ev.async_graphql_query.await_args_list == [
        call(QUERY_MEASUREMENTS, {**base, "after": None}),
        call(QUERY_MEASUREMENTS, {**base, "after": "c1"}),
        call(QUERY_MEASUREMENTS, {**base, "after": "c2"}),
    ]


async def test_query_measurements_uses_the_electricity_filter_for_electricity(
    hass: HomeAssistant,
) -> None:
    ev = _ev(side_effect=_pages(_page([])))
    await _consumption(hass, ev)._async_query_measurements(
        "42", "electricity", T0, T0, 5
    )
    assert ev.async_graphql_query.await_args.args[1]["filters"] == [
        MEASUREMENT_FILTERS["electricity"]
    ]


async def test_query_measurements_with_limit_one_never_pages(
    hass: HomeAssistant,
) -> None:
    ev = _ev(side_effect=_pages(_page([_node(T0)], True, "more")))
    readings = await _consumption(hass, ev)._async_query_measurements(
        "42", "gas", T0, T0, 1
    )
    assert len(readings) == 1


@pytest.mark.parametrize(
    "has_next, cursor",
    [(True, None), (True, ""), (False, "cursor"), (False, None)],
)
async def test_query_measurements_stops_unless_there_is_a_next_page_and_a_cursor(
    hass: HomeAssistant, has_next, cursor
) -> None:
    ev = _ev(side_effect=_pages(_page([_node(T0)], has_next, cursor)))
    readings = await _consumption(hass, ev)._async_query_measurements(
        "42", "gas", T0, T0, 50
    )
    assert len(readings) == 1
    assert ev.async_graphql_query.await_count == 1


@pytest.mark.parametrize(
    "response", [{}, {"property": None}, {"property": {"measurements": None}}]
)
async def test_query_measurements_tolerates_missing_data(
    hass: HomeAssistant, response
) -> None:
    ev = _ev(response)
    assert (
        await _consumption(hass, ev)._async_query_measurements("42", "gas", T0, T0, 50)
        == []
    )


# ── _async_query_split_on_timeout ──────────────────────────────────────────────


def _hours(n: float) -> timedelta:
    return timedelta(hours=n)


async def test_a_timed_out_query_is_halved_until_it_fits(
    hass: HomeAssistant, sleeps, caplog
) -> None:
    coord = _consumption(hass)
    calls = []

    async def fake_query(property_id, fuel, start, end, limit):
        calls.append((property_id, fuel, start, end, limit))
        if end - start > _hours(6):
            raise _timeout()
        return [_reading(start)]

    coord._async_query_measurements = fake_query
    end = T0 + _hours(24)

    with caplog.at_level(logging.INFO, logger=energy.__name__):
        readings = await coord._async_query_split_on_timeout("42", "gas", T0, end, 777)

    assert (
        "E.ON Next timed out on gas readings 2026-10-01 00:00:00+00:00 to 2026-10-02 00:00:00+00:00; "
        "retrying as two smaller queries"
    ) in caplog.messages
    assert [r.start for r in readings] == [T0 + _hours(h) for h in (0, 6, 12, 18)]
    assert calls == [
        ("42", "gas", T0, end, 777),  # whole range: times out
        ("42", "gas", T0, T0 + _hours(12), 777),  # first half: times out
        ("42", "gas", T0, T0 + _hours(6), 777),
        ("42", "gas", T0 + _hours(6), T0 + _hours(12), 777),
        ("42", "gas", T0 + _hours(12), end, 777),  # second half: times out
        ("42", "gas", T0 + _hours(12), T0 + _hours(18), 777),
        ("42", "gas", T0 + _hours(18), end, 777),
    ]
    assert sleeps == [2, 2, 1, 1, 2, 1]


async def test_a_range_is_split_down_to_exactly_the_minimum_size(
    hass: HomeAssistant, sleeps
) -> None:
    """12h halves into 6h (the minimum), but a 6h range is not split further."""
    coord = _consumption(hass)
    calls = []

    async def fake_query(property_id, fuel, start, end, limit):
        calls.append(end - start)
        if end - start > _hours(6):
            raise _timeout()
        return []

    coord._async_query_measurements = fake_query
    await coord._async_query_split_on_timeout("42", "gas", T0, T0 + _hours(12), 10)
    assert calls == [_hours(12), _hours(6), _hours(6)]

    calls.clear()
    coord._async_query_measurements = AsyncMock(side_effect=_timeout())
    with pytest.raises(UpdateFailed):
        await coord._async_query_split_on_timeout("42", "gas", T0, T0 + _hours(6), 10)
    assert coord._async_query_measurements.await_count == 1


@pytest.mark.parametrize(
    "error", [UpdateFailed("bad request"), _timeout(400), _timeout(500)]
)
async def test_other_errors_are_not_retried(hass: HomeAssistant, sleeps, error) -> None:
    coord = _consumption(hass)
    coord._async_query_measurements = AsyncMock(side_effect=error)
    with pytest.raises(UpdateFailed):
        await coord._async_query_split_on_timeout("42", "gas", T0, T0 + _hours(24), 10)
    assert coord._async_query_measurements.await_count == 1
    assert sleeps == []


# ── _async_find_first_reading ──────────────────────────────────────────────────


async def test_first_reading_search_walks_windows_oldest_first(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    end = T0 + timedelta(days=75)
    calls = []
    found = T0 + timedelta(days=61, hours=3)

    async def fake_query(property_id, fuel, start, window_end, limit):
        calls.append((property_id, fuel, start, window_end, limit))
        _guard(calls)
        return [_reading(found)] if start >= T0 + timedelta(days=60) else []

    coord._async_query_measurements = fake_query

    assert await coord._async_find_first_reading("42", "gas", T0, end) == found
    assert calls == [
        ("42", "gas", T0, T0 + timedelta(days=30), 1),
        ("42", "gas", T0 + timedelta(days=30), T0 + timedelta(days=60), 1),
        ("42", "gas", T0 + timedelta(days=60), end, 1),  # last window stops at `end`
    ]
    assert sleeps == [1, 1]  # a pause between empty windows, none once found


async def test_first_reading_search_returns_none_when_nothing_is_there(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    calls = []

    async def empty(*args):
        calls.append(args)
        _guard(calls)
        return []

    coord._async_query_measurements = empty
    end = T0 + timedelta(days=75)

    assert await coord._async_find_first_reading("42", "gas", T0, end) is None
    assert len(calls) == 3  # and it stops at `end`
    assert sleeps == [1, 1]  # no pause after the last window


async def test_first_reading_search_shrinks_its_window_after_a_timeout(
    hass: HomeAssistant, sleeps, caplog
) -> None:
    coord = _consumption(hass)
    calls = []

    async def fake_query(property_id, fuel, start, window_end, limit):
        calls.append((start, window_end))
        _guard(calls)
        if window_end - start > _hours(100):
            raise _timeout()
        return []

    coord._async_query_measurements = fake_query
    end = T0 + timedelta(days=40)  # 960h

    with caplog.at_level(logging.INFO, logger=energy.__name__):
        assert await coord._async_find_first_reading("42", "gas", T0, end) is None

    assert caplog.messages[0] == (
        "E.ON Next timed out looking for the first gas reading; searching 15 days, 0:00:00 at a time instead"
    )
    # 720h -> 360h -> 180h all time out at the same start, then 90h works and stays 90h
    assert calls[:3] == [
        (T0, T0 + _hours(720)),
        (T0, T0 + _hours(360)),
        (T0, T0 + _hours(180)),
    ]
    windows = [
        (T0 + _hours(90 * i), min(T0 + _hours(90 * (i + 1)), end)) for i in range(11)
    ]
    assert calls[3:] == [(T0, T0 + _hours(90)), *windows[1:]]
    assert sleeps[:3] == [2, 2, 2]


async def test_first_reading_search_gives_up_below_the_minimum_window(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    sizes = []

    async def fake_query(property_id, fuel, start, window_end, limit):
        sizes.append(window_end - start)
        _guard(sizes)
        raise _timeout()

    coord._async_query_measurements = fake_query
    with patch.object(energy, "MEASUREMENTS_MIN_SPLIT_HOURS", 11):
        with pytest.raises(UpdateFailed):
            await coord._async_find_first_reading(
                "42", "gas", T0, T0 + timedelta(days=60)
            )

    # 22h would halve to exactly the 11h minimum, so it still shrinks; 11h cannot
    assert sizes == [_hours(h) for h in (720, 360, 180, 90, 45, 22, 11)]


async def test_first_reading_search_does_not_retry_other_errors(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    coord._async_query_measurements = AsyncMock(side_effect=UpdateFailed("bad"))
    with pytest.raises(UpdateFailed):
        await coord._async_find_first_reading("42", "gas", T0, T0 + timedelta(days=60))
    assert coord._async_query_measurements.await_count == 1
    assert sleeps == []


# ── _async_refetch_by_day ──────────────────────────────────────────────────────


async def test_refetch_by_day_queries_one_day_at_a_time(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    calls = []

    async def fake_split(property_id, fuel, start, end, limit):
        calls.append((property_id, fuel, start, end, limit))
        _guard(calls)
        return [_reading(start)]

    coord._async_query_split_on_timeout = fake_split
    end = T0 + timedelta(days=2, hours=12)

    readings = await coord._async_refetch_by_day("42", "gas", T0, end)

    day = timedelta(days=1)
    assert calls == [
        ("42", "gas", T0, T0 + day, MEASUREMENTS_PAGE_SIZE),
        ("42", "gas", T0 + day, T0 + 2 * day, MEASUREMENTS_PAGE_SIZE),
        ("42", "gas", T0 + 2 * day, end, MEASUREMENTS_PAGE_SIZE),
    ]
    assert [r.start for r in readings] == [T0, T0 + day, T0 + 2 * day]
    assert sleeps == [1, 1, 1]


# ── _async_iter_readings ───────────────────────────────────────────────────────


async def test_iter_readings_chunks_by_week_and_only_asks_properties_that_have_started(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass, property_ids=("A", "B"))
    end = T0 + timedelta(days=15, hours=3)
    firsts = {
        "A": T0 + timedelta(days=14),
        "B": T0,
    }  # A starts exactly where week 2 ends
    seen = []

    async def fake_first(property_id, fuel, start, window_end):
        seen.append(("first", property_id, fuel, start, window_end))
        return firsts[property_id]

    async def fake_split(property_id, fuel, start, window_end, limit):
        seen.append(("split", property_id, fuel, start, window_end, limit))
        _guard(seen)
        kwh = {"A": 10.0, "B": 1.0}[property_id]
        # B has no costs in the last chunk, so that chunk is fetched again by day
        cost = (
            None if (property_id == "B" and start >= T0 + timedelta(days=14)) else 0.1
        )
        return [_reading(start, kwh, cost)]

    async def fake_refetch(property_id, fuel, start, window_end):
        seen.append(("refetch", property_id, fuel, start, window_end))
        return [_reading(start, 5.0, 0.5)]

    coord._async_find_first_reading = fake_first
    coord._async_query_split_on_timeout = fake_split
    coord._async_refetch_by_day = fake_refetch

    chunks = [item async for item in coord._async_iter_readings("gas", T0, end)]

    week = timedelta(days=7)
    assert [window_end for window_end, _ in chunks] == [T0 + week, T0 + 2 * week, end]
    assert [[r.kwh for r in readings] for _, readings in chunks] == [
        [1.0],  # week 1: only B
        [1.0],  # week 2: only B, because A's first reading is not before the week's end
        [
            10.0,
            5.0,
        ],  # last week: A, plus B's day-by-day refetch replacing its costless chunk
    ]
    # Each reading says which property it is for, so days are tracked per property
    assert [[r.property_id for r in readings] for _, readings in chunks] == [
        ["B"],
        ["B"],
        ["A", "B"],
    ]
    assert seen == [
        ("first", "A", "gas", T0, end),
        ("first", "B", "gas", T0, end),
        ("split", "B", "gas", T0, T0 + week, MEASUREMENTS_PAGE_SIZE),
        ("split", "B", "gas", T0 + week, T0 + 2 * week, MEASUREMENTS_PAGE_SIZE),
        ("split", "A", "gas", T0 + 2 * week, end, MEASUREMENTS_PAGE_SIZE),
        ("split", "B", "gas", T0 + 2 * week, end, MEASUREMENTS_PAGE_SIZE),
        ("refetch", "B", "gas", T0 + 2 * week, end),
    ]
    assert sleeps == [1, 1]  # between chunks, but not after the last one


async def test_iter_readings_starts_at_the_first_reading_on_a_whole_hour(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    coord._async_find_first_reading = AsyncMock(
        return_value=T0 + timedelta(days=100, hours=5, minutes=30)
    )
    split_calls = []

    async def split(*args):
        split_calls.append(args)
        _guard(split_calls)
        return []

    coord._async_query_split_on_timeout = AsyncMock(side_effect=split)
    end = T0 + timedelta(days=101)

    chunks = [item async for item in coord._async_iter_readings("gas", T0, end)]

    coord._async_query_split_on_timeout.assert_awaited_once_with(
        "42", "gas", T0 + timedelta(days=100, hours=5), end, MEASUREMENTS_PAGE_SIZE
    )
    assert chunks == [(end, [])]


async def test_iter_readings_yields_nothing_when_no_property_has_readings(
    hass: HomeAssistant, sleeps
) -> None:
    coord = _consumption(hass)
    coord._async_find_first_reading = AsyncMock(return_value=None)
    coord._async_query_split_on_timeout = AsyncMock()

    assert [
        item
        async for item in coord._async_iter_readings("gas", T0, T0 + timedelta(days=9))
    ] == []
    coord._async_query_split_on_timeout.assert_not_awaited()


# ── _async_import_fuel, end to end through Home Assistant ──────────────────────


class RecordingKraken(FakeKraken):
    """FakeKraken that also remembers the variables of each measurements query."""

    def __init__(self) -> None:
        super().__init__()
        self.variables: list[dict] = []

    async def query(self, _self, query, variables=None):
        if "GetMeasurements" in query:
            self.variables.append(variables)
        return await super().query(_self, query, variables)


async def _refresh(hass: HomeAssistant, data, fake: FakeKraken) -> None:
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        await data.consumption.async_refresh()
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_first_import_looks_back_730_days_from_midnight(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-11-03T21:47:13+00:00")
    fake = RecordingKraken()
    await _setup(hass, fake)

    # The very first probe starts exactly 730 days back, at midnight
    assert fake.variables[0]["startAt"] == "2024-11-03T00:00:00+00:00"
    assert fake.variables[0]["first"] == 1
    assert (
        fake.variables[0]["endAt"] == "2024-12-03T00:00:00+00:00"
    )  # one 30-day probe window


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_import_warns_how_many_half_hours_had_no_cost(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    caplog,
) -> None:
    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    # 15 days across three weekly chunks, none of them with a cost
    fake.readings["electricity"] = [
        {**r, "metaData": {"statistics": []}}
        for r in _half_hours(datetime(2026, 10, 7, tzinfo=UTC), 48 * 15, 0.25, 24.355)
    ]
    with caplog.at_level(logging.WARNING, logger=energy.__name__):
        await _setup(hass, fake)
        await async_wait_recording_done(hass)

    assert (
        "E.ON Next returned 720 of 720 electricity half-hours without a cost; "
        "they are imported with no cost" in caplog.text
    )
    assert "gas half-hours without a cost" not in caplog.text
    # ...and they are still imported, with a zero cost
    cost = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "cost"))
    assert len(cost) == 24 * 15
    assert cost[-1]["sum"] == 0


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_an_import_with_nothing_new_keeps_the_previous_data_up_to_date_sensor(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-11-03T21:00:00+00:00")
    fake = FakeKraken()
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 10, 7, tzinfo=UTC), 48 * 10, 0.25, 24.355
    )
    entry = await _setup(hass, fake)
    await async_wait_recording_done(hass)
    data = hass.data[DOMAIN][entry.entry_id]
    previous = data.consumption.data["electricity"]
    assert previous == datetime(2026, 10, 17, tzinfo=UTC)

    fake.readings["electricity"] = []
    await _refresh(hass, data, fake)

    assert data.consumption.last_update_success
    assert data.consumption.data["electricity"] == previous
    assert data.consumption.data["gas"] is None


# ── _async_sums_before and the choice of where an import starts ────────────────


def _instance(result):
    job = AsyncMock(return_value=result)
    return SimpleNamespace(async_add_executor_job=job), job


async def test_sums_before_asks_for_each_statistics_hourly_sum_over_the_previous_30_days(
    hass: HomeAssistant,
) -> None:
    coord = _consumption(hass)
    when = T0 + timedelta(days=60)
    rows = {
        "c": [{"sum": 4.0}, {"sum": 7.5}],
        "p": [{"sum": None}],
        "g": [{"sum": 0}],
        "none": [],
    }
    instance, job = _instance(rows)

    with patch.object(energy, "get_instance", return_value=instance):
        result = await coord._async_sums_before(when, {"c", "p", "g", "none"})

    job.assert_awaited_once_with(
        energy.statistics_during_period,
        hass,
        when - timedelta(days=30),
        when,
        {"c", "p", "g", "none"},
        "hour",
        None,
        {"sum"},
    )
    # The latest sum wins; a missing or zero sum is zero, never 1.0; empty ones are left out
    assert result == {"c": 7.5, "p": 0.0, "g": 0.0}


def _batches(*batches):
    """A stand-in for _async_iter_readings yielding the given (window end, readings)."""

    async def generator(fuel, start, end):
        for batch in batches:
            yield batch

    return MagicMock(side_effect=generator)


CONSUMPTION_ID = statistic_id(ACCOUNT, "electricity", "consumption")
COST_ID = statistic_id(ACCOUNT, "electricity", "cost")
NOW = datetime(2026, 11, 3, 21, 47, 13, 654321, tzinfo=UTC)


async def test_a_first_import_backfills_from_midnight_730_days_ago(
    hass: HomeAssistant, caplog
) -> None:
    coord = _consumption(hass)
    coord._async_iter_readings = _batches()
    coord._async_sums_before = AsyncMock()
    instance, job = _instance({})

    with (
        caplog.at_level(logging.INFO, logger=energy.__name__),
        patch.object(energy, "get_instance", return_value=instance),
        patch.object(energy.dt_util, "utcnow", return_value=NOW),
    ):
        assert await coord._async_import_fuel("electricity", False) is None

    job.assert_awaited_once_with(
        energy.get_last_statistics, hass, 1, CONSUMPTION_ID, True, {"sum"}
    )
    coord._async_iter_readings.assert_called_once_with(
        "electricity", datetime(2024, 11, 3, tzinfo=UTC), NOW
    )
    coord._async_sums_before.assert_not_awaited()
    assert (
        "Backfilling E.ON Next electricity readings; this can take a minute"
        in caplog.messages
    )


async def test_a_later_import_overlaps_the_last_statistic_and_continues_its_sums(
    hass: HomeAssistant,
) -> None:
    coord = _consumption(hass)
    early_end = T0 + timedelta(days=5)
    late_end = T0 + timedelta(days=9)
    coord._async_iter_readings = _batches(
        (T0 + timedelta(days=7), [_reading(late_end - timedelta(minutes=30))]),
        (T0 + timedelta(days=14), [_reading(early_end - timedelta(minutes=30))]),
    )
    coord._async_sums_before = AsyncMock(
        return_value={CONSUMPTION_ID: 100.0, COST_ID: 20.0}
    )
    written = []
    coord._write_statistics = MagicMock(
        side_effect=lambda *args: written.append(dict(args[2]))
    )
    instance, _job = _instance({CONSUMPTION_ID: [{"start": T0.timestamp()}]})

    with (
        patch.object(energy, "get_instance", return_value=instance),
        patch.object(energy.dt_util, "utcnow", return_value=NOW),
    ):
        latest = await coord._async_import_fuel("electricity", False)

    fetch_from = T0 - timedelta(days=3)
    coord._async_sums_before.assert_awaited_once_with(
        fetch_from, {CONSUMPTION_ID, COST_ID}
    )
    coord._async_iter_readings.assert_called_once_with("electricity", fetch_from, NOW)
    assert written == [{CONSUMPTION_ID: 100.0, COST_ID: 20.0}] * 2
    assert latest == late_end  # the latest end, even if a later batch ends earlier


async def test_a_resumed_full_import_continues_from_its_saved_progress(
    hass: HomeAssistant, caplog
) -> None:
    entry = _entry(
        hass, **{CONF_BACKFILL_PROGRESS: {"electricity": "2026-10-14T00:00:00+00:00"}}
    )
    coord = _consumption(hass, entry=entry)
    coord._async_iter_readings = _batches()
    coord._async_sums_before = AsyncMock(return_value={})
    instance, job = _instance({})

    with (
        caplog.at_level(logging.INFO, logger=energy.__name__),
        patch.object(energy, "get_instance", return_value=instance),
        patch.object(energy.dt_util, "utcnow", return_value=NOW),
    ):
        await coord._async_import_fuel("electricity", True)

    resume = datetime(2026, 10, 14, tzinfo=UTC)
    coord._async_sums_before.assert_awaited_once_with(resume, {CONSUMPTION_ID, COST_ID})
    coord._async_iter_readings.assert_called_once_with("electricity", resume, NOW)
    job.assert_not_awaited()  # it did not go looking for the last statistic
    assert (
        "Resuming E.ON Next electricity backfill from 2026-10-14 00:00:00+00:00"
        in caplog.messages
    )
