"""Tests for the 1.2 config-entry migration (device naming).

Entries made before minor version 2 keep a device named after the car E.ON is
linked to, so nothing of the user's is renamed; new entries use "E.ON Next".
"""
from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.eon_next_home as integration
from custom_components.eon_next_home.config_flow import EonNextHomeConfigFlow
from custom_components.eon_next_home.const import CONF_NAME_DEVICE_AFTER_VEHICLE, DOMAIN

DATA = {"account_number": "A-1", "api_key": "sk_live_test"}


def _entry(hass, version=1, minor_version=1, data=None):
    entry = MockConfigEntry(domain=DOMAIN, version=version, minor_version=minor_version, data=data or dict(DATA))
    entry.add_to_hass(hass)
    return entry


async def test_entries_from_before_keep_the_car_name(hass, caplog) -> None:
    entry = _entry(hass)
    with caplog.at_level("DEBUG", logger="custom_components.eon_next_home"):
        assert await integration.async_migrate_entry(hass, entry) is True
    assert [r.getMessage() for r in caplog.records if r.name == "custom_components.eon_next_home"] == [
        f"Migrated E.ON Next entry {entry.entry_id} to version 1.2"
    ]
    assert entry.minor_version == 2
    assert entry.version == 1
    assert entry.data == {**DATA, CONF_NAME_DEVICE_AFTER_VEHICLE: True}


async def test_current_entries_are_left_alone(hass, caplog) -> None:
    entry = _entry(hass, minor_version=2)
    with caplog.at_level("DEBUG", logger="custom_components.eon_next_home"):
        assert await integration.async_migrate_entry(hass, entry) is True
    assert not [r for r in caplog.records if r.name == "custom_components.eon_next_home"]
    assert entry.minor_version == 2
    assert entry.data == DATA


async def test_a_later_minor_version_is_left_alone(hass) -> None:
    entry = _entry(hass, minor_version=3)
    assert await integration.async_migrate_entry(hass, entry) is True
    assert entry.minor_version == 3
    assert entry.data == DATA


@pytest.mark.parametrize("version", [2, 3])
async def test_an_entry_from_a_newer_major_version_is_refused(hass, version) -> None:
    entry = _entry(hass, version=version)
    assert await integration.async_migrate_entry(hass, entry) is False
    assert entry.data == DATA


def test_new_entries_are_made_at_1_2() -> None:
    assert (EonNextHomeConfigFlow.VERSION, EonNextHomeConfigFlow.MINOR_VERSION) == (1, 2)
