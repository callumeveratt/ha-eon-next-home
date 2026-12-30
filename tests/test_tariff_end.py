"""Tests for the Tariff Ends sensors and the repair raised before a tariff ends.

Fixed-term tariffs such as Next Drive Smart run for a year. The integration
already fetched each agreement's end date; now it shows it, and six weeks
before the end, if E.ON holds no follow-on agreement for that fuel, it raises
a repair so the household can choose their next tariff in time.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from test_energy import ACCOUNT, TARIFFS, FakeKraken, _no_sleep, _setup

from custom_components.eon_next_home import async_remove_entry
from custom_components.eon_next_home.const import DOMAIN, TARIFF_ENDING_WARNING_DAYS
from custom_components.eon_next_home.energy import (
    _parse_tariff,
    tariff_ending_issue_id,
)

ENDS = datetime(2027, 4, 29, 23, 0, tzinfo=UTC)  # midnight at the start of 30 Apr, BST
ACTIVE = TARIFFS["account"]["electricityAgreements"]


def _agreement(valid_from, revoked=False, export=False):
    return {
        "validFrom": valid_from,
        "isRevoked": revoked,
        "tariff": {"isExport": export},
    }


def test_the_end_date_comes_from_the_active_agreement() -> None:
    tariff = _parse_tariff("electricity", ACTIVE)
    assert tariff.ends == ENDS
    assert tariff.renewed is False


@pytest.mark.parametrize(
    "others, renewed",
    [
        # Only the active agreement itself
        ([_agreement("2026-04-29T23:00:00+00:00")], False),
        # A follow-on agreement starting when this one ends...
        (
            [
                _agreement("2026-04-29T23:00:00+00:00"),
                _agreement("2027-04-29T23:00:00+00:00"),
            ],
            True,
        ),
        # ...or later
        ([_agreement("2027-06-01T00:00:00+00:00")], True),
        # A revoked one doesn't count
        ([_agreement("2027-04-29T23:00:00+00:00", revoked=True)], False),
        # Nor does an export agreement
        ([_agreement("2027-04-29T23:00:00+00:00", export=True)], False),
        # Nor one that starts before the end
        ([_agreement("2027-04-29T22:59:59+00:00")], False),
        # Nor one with no start date
        ([{"validFrom": None}], False),
        # Gas agreements carry no tariff in this part of the query
        ([{"validFrom": "2027-04-29T23:00:00+00:00", "isRevoked": False}], True),
    ],
)
def test_renewed_means_a_later_import_agreement(others, renewed) -> None:
    assert _parse_tariff("electricity", ACTIVE, others).renewed is renewed


def test_an_open_ended_tariff_has_no_end_and_is_never_renewed() -> None:
    open_ended = [{**ACTIVE[0], "validTo": None}]
    tariff = _parse_tariff(
        "electricity", open_ended, [_agreement("2030-01-01T00:00:00+00:00")]
    )
    assert tariff.ends is None
    assert tariff.renewed is False


def _with_follow_on(fuel_key):
    data = copy.deepcopy(TARIFFS)
    data["account"][fuel_key] = [_agreement("2027-04-29T23:00:00+00:00")]
    return data


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108
async def test_sensors_per_fuel(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-11-03T05:50:00+00:00")
    await _setup(hass, FakeKraken())
    for fuel in ("electricity", "gas"):
        state = hass.states.get(f"sensor.e_on_next_{fuel}_meter_tariff_ends")
        assert state.state == "2027-04-29T23:00:00+00:00"
        assert state.attributes["device_class"] == "timestamp"
        assert state.attributes["tariff"] == "Next Drive Smart V6.5"
        assert state.attributes["renewed"] is False
    # Months away: no repair yet
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(hass, "electricity"))
        is None
    )


def _coordinator(hass):
    return hass.config_entries.async_entries(DOMAIN)[0].runtime_data.tariffs


def _issue_id(hass: HomeAssistant, fuel: str) -> str:
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    return tariff_ending_issue_id(entry_id, fuel)


@pytest.mark.parametrize(
    "now, raised",
    [
        # One second before the six weeks start
        ("2027-03-18T22:59:59+00:00", False),
        # Six weeks before the end
        ("2027-03-18T23:00:00+00:00", True),
        # The last minute of the tariff
        ("2027-04-29T22:59:00+00:00", True),
        # Ended
        ("2027-04-29T23:00:00+00:00", False),
    ],
)
@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108
async def test_the_repair_appears_six_weeks_before_the_end(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
    *,
    now,
    raised,
) -> None:
    assert TARIFF_ENDING_WARNING_DAYS == 42
    # UK time: the agreement ends at midnight local time (23:00 UTC in BST)
    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to("2026-11-03T05:50:00+00:00")
    await _setup(hass, FakeKraken())
    tariffs = _coordinator(hass)
    freezer.move_to(now)
    tariffs._update_ending_issue("electricity", tariffs.data["electricity"])
    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(hass, "electricity"))
    assert (issue is not None) is raised
    if raised:
        assert issue.translation_key == "tariff_ending"
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.is_fixable is False
        assert issue.translation_placeholders == {
            "fuel": "electricity",
            "tariff": "Next Drive Smart V6.5",
            # The agreement ends at midnight, so the 29th is its last day
            "last_day": "29 April 2027",
        }


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108
async def test_the_repair_clears_once_renewed_and_is_never_raised_without_a_date(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to("2026-11-03T05:50:00+00:00")
    await _setup(hass, FakeKraken())
    tariffs = _coordinator(hass)
    issues = ir.async_get(hass)
    issue_id = _issue_id(hass, "gas")
    freezer.move_to("2027-04-01T12:00:00+00:00")
    tariffs._update_ending_issue("gas", tariffs.data["gas"])
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    # The household picks a new tariff: E.ON now shows a follow-on agreement
    renewed = _parse_tariff(
        "gas",
        TARIFFS["account"]["gasAgreements"],
        [_agreement("2027-04-29T23:00:00+00:00")],
    )
    tariffs._update_ending_issue("gas", renewed)
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    # An end that isn't at midnight: that day is the last one
    midday = _parse_tariff(
        "gas",
        [
            {
                **TARIFFS["account"]["gasAgreements"][0],
                "validTo": "2027-04-20T12:00:00+00:00",
            }
        ],
    )
    tariffs._update_ending_issue("gas", midday)
    assert (
        issues.async_get_issue(DOMAIN, issue_id).translation_placeholders["last_day"]
        == "20 April 2027"
    )
    # A tariff E.ON gives no name for
    unnamed = _parse_tariff("gas", TARIFFS["account"]["gasAgreements"])
    unnamed.display_name = None
    tariffs._update_ending_issue("gas", unnamed)
    assert (
        issues.async_get_issue(DOMAIN, issue_id).translation_placeholders["tariff"]
        == "your tariff"
    )
    # No tariff, or one with no end date, never raises it
    tariffs._update_ending_issue("gas", None)
    tariffs._update_ending_issue("gas", SimpleNamespace(ends=None, renewed=False))
    assert issues.async_get_issue(DOMAIN, issue_id) is None


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108
async def test_a_poll_raises_it_for_each_fuel_and_a_follow_on_clears_it(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2027-04-01T12:00:00+00:00")
    fake = FakeKraken()
    await _setup(hass, fake)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, _issue_id(hass, "electricity")) is not None
    assert issues.async_get_issue(DOMAIN, _issue_id(hass, "gas")) is not None
    # Renewed electricity only: the next poll clears that one and keeps gas
    tariffs = _coordinator(hass)
    with patch.object(
        tariffs._ev,
        "async_graphql_query",
        return_value=_with_follow_on("allElectricityAgreements"),
    ):
        await tariffs.async_refresh()
    assert tariffs.data["electricity"].renewed is True
    assert issues.async_get_issue(DOMAIN, _issue_id(hass, "electricity")) is None
    assert issues.async_get_issue(DOMAIN, _issue_id(hass, "gas")) is not None
    state = hass.states.get("sensor.e_on_next_electricity_meter_tariff_ends")
    assert state.attributes["renewed"] is True
    # Then gas: its follow-on comes from the gas agreements
    with patch.object(
        tariffs._ev,
        "async_graphql_query",
        return_value=_with_follow_on("allGasAgreements"),
    ):
        await tariffs.async_refresh()
    assert tariffs.data["gas"].renewed is True
    assert tariffs.data["electricity"].renewed is False
    assert issues.async_get_issue(DOMAIN, _issue_id(hass, "gas")) is None


async def test_removing_the_integration_clears_both_repairs(
    hass: HomeAssistant,
) -> None:
    registry = ir.async_get(hass)
    # This entry's, and the account-number IDs earlier versions used
    ids = [
        tariff_ending_issue_id(owner, fuel)
        for owner in ("E1", ACCOUNT)
        for fuel in ("electricity", "gas")
    ]
    for issue_id in ids:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="tariff_ending",
        )
    await async_remove_entry(
        hass, SimpleNamespace(entry_id="E1", data={"account_number": ACCOUNT})
    )
    assert [registry.async_get_issue(DOMAIN, i) for i in ids] == [None] * 4
    # An entry without an account number is left alone rather than failing
    await async_remove_entry(hass, SimpleNamespace(entry_id="E2", data={}))


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108
async def test_the_repair_under_the_account_number_is_replaced(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2027-04-01T12:00:00+00:00")
    old = tariff_ending_issue_id(ACCOUNT, "gas")
    ir.async_create_issue(
        hass,
        DOMAIN,
        old,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="tariff_ending",
    )
    ir.async_ignore_issue(hass, DOMAIN, old, True)
    await _setup(hass, FakeKraken())
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, old) is None
    new = registry.async_get_issue(DOMAIN, _issue_id(hass, "gas"))
    # Ignored before the upgrade, ignored still
    assert new.dismissed_version is not None
    assert not [i for _, i in registry.issues if ACCOUNT in i]


def test_issue_ids_are_per_entry_and_fuel() -> None:
    assert tariff_ending_issue_id("E1", "gas") == "tariff_ending_E1_gas"


def test_last_day() -> None:
    import zoneinfo
    from datetime import date

    from homeassistant.util import dt as dt_util

    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(zoneinfo.ZoneInfo("Europe/London"))
    try:
        tariff = _parse_tariff("electricity", ACTIVE)
        # Ends at midnight at the start of 30 April (BST): 29 April is its last day
        assert tariff.last_day == date(2027, 4, 29)
        # Ending part-way through a day: that day
        assert _parse_tariff(
            "electricity", [{**ACTIVE[0], "validTo": "2027-04-20T12:00:00+00:00"}]
        ).last_day == date(2027, 4, 20)
        # Open-ended
        assert (
            _parse_tariff("electricity", [{**ACTIVE[0], "validTo": None}]).last_day
            is None
        )
    finally:
        dt_util.set_default_time_zone(previous)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", lambda _s: _no_sleep(_s))  # noqa: PLW0108
async def test_the_sensor_shows_the_last_day(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations,
    freezer: FrozenDateTimeFactory,
) -> None:
    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to("2026-11-03T05:50:00+00:00")
    await _setup(hass, FakeKraken())
    state = hass.states.get("sensor.e_on_next_gas_meter_tariff_ends")
    assert state.attributes["last_day"] == "2027-04-29"
    # No tariff: unavailable, like the other tariff sensors; nothing to report
    tariffs = _coordinator(hass)
    tariffs.async_set_updated_data({"electricity": None, "gas": None})
    await hass.async_block_till_done()
    assert (
        hass.states.get("sensor.e_on_next_gas_meter_tariff_ends").state == "unavailable"
    )
    from custom_components.eon_next_home.sensor import EonNextTariffEndsSensor

    sensor = EonNextTariffEndsSensor(tariffs, "gas")
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {
        "tariff": None,
        "last_day": None,
        "renewed": None,
    }
