"""Tests for the config-entry migrations: device naming (1.2), paused cars (1.3).

Entries made before minor version 2 keep a device named after the car E.ON is
linked to, so nothing of the user's is renamed; new entries use "E.ON Next".
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_API_KEY
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.eon_next_home as integration
from custom_components.eon_next_home.config_flow import EonNextHomeConfigFlow
from custom_components.eon_next_home.const import (
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    CONF_PAUSED_VEHICLES,
    DOMAIN,
)

DATA = {"account_number": "A-1", "api_key": "sk_live_test"}


def _entry(hass, version=1, minor_version=1, data=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=version,
        minor_version=minor_version,
        data=data or dict(DATA),
    )
    entry.add_to_hass(hass)
    return entry


async def test_entries_from_before_keep_the_car_name(hass, caplog) -> None:
    entry = _entry(hass)
    with caplog.at_level("DEBUG", logger="custom_components.eon_next_home"):
        assert await integration.async_migrate_entry(hass, entry) is True
    assert [
        r.getMessage()
        for r in caplog.records
        if r.name == "custom_components.eon_next_home"
    ] == [
        f"Migrated E.ON Next entry {entry.entry_id} to version 1.2",
        f"Migrated E.ON Next entry {entry.entry_id} to version 1.3",
    ]
    assert entry.minor_version == 3
    assert entry.version == 1
    assert entry.data == {**DATA, CONF_NAME_DEVICE_AFTER_VEHICLE: True}


async def test_current_entries_are_left_alone(hass, caplog) -> None:
    entry = _entry(hass, minor_version=3)
    with caplog.at_level("DEBUG", logger="custom_components.eon_next_home"):
        assert await integration.async_migrate_entry(hass, entry) is True
    assert not [
        r for r in caplog.records if r.name == "custom_components.eon_next_home"
    ]
    assert entry.minor_version == 3
    assert entry.data == DATA


async def test_a_later_minor_version_is_left_alone(hass) -> None:
    entry = _entry(hass, minor_version=4)
    assert await integration.async_migrate_entry(hass, entry) is True
    assert entry.minor_version == 4
    assert entry.data == DATA


@pytest.mark.parametrize("version", [2, 3])
async def test_an_entry_from_a_newer_major_version_is_refused(hass, version) -> None:
    entry = _entry(hass, version=version)
    assert await integration.async_migrate_entry(hass, entry) is False
    assert entry.data == DATA


async def test_the_car_shown_before_is_taken_as_maybe_paused(hass) -> None:
    data = {**DATA, CONF_DEVICE_ID: "D"}
    entry = _entry(hass, minor_version=2, data=data)
    assert await integration.async_migrate_entry(hass, entry) is True
    assert entry.minor_version == 3
    assert entry.data == {**data, CONF_PAUSED_VEHICLES: ["D"]}


def test_new_entries_are_made_at_1_3() -> None:
    assert (EonNextHomeConfigFlow.VERSION, EonNextHomeConfigFlow.MINOR_VERSION) == (
        1,
        3,
    )


async def _reauth(hass, entry):
    """Re-sign-in with a new API key; returns the flow's result."""
    with (
        patch(
            "custom_components.eon_next_home.config_flow.async_obtain_token",
            AsyncMock(return_value=("new-token", 2000000000)),
        ),
        patch(
            "custom_components.eon_next_home.config_flow.async_get_account_numbers",
            AsyncMock(return_value=["A-1"]),
        ),
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
    ):
        result = await entry.start_reauth_flow(hass)
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "sk_live_new"}
        )


@pytest.mark.parametrize("named_after_car", [True, False])
async def test_reauth_keeps_whether_the_device_is_named_after_the_car(
    recorder_mock, hass, enable_custom_integrations, named_after_car
) -> None:
    # An entry migrated from minor version 1 carries the flag; reauth replaces
    # the entry's data, and the migration won't run again to restore it
    data = {"account_number": "A-1", "api_key": "old-key", "device_id": "DEV1"}
    if named_after_car:
        data[CONF_NAME_DEVICE_AFTER_VEHICLE] = True
    entry = _entry(hass, minor_version=2, data=data)
    result = await _reauth(hass, entry)
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    # The new key, the cached device, and the flag only if it was there
    assert entry.data["api_key"] == "sk_live_new"
    assert entry.data["device_id"] == "DEV1"
    assert entry.data.get(CONF_NAME_DEVICE_AFTER_VEHICLE, False) is named_after_car
    assert entry.minor_version == 2
