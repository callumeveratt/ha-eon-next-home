"""Diagnostics for E.ON Next Home (Settings → Devices & services → Download diagnostics).

Everything the integration last read from E.ON Next, with credentials and
anything that identifies the account or the person removed, so it can be
attached to an issue.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_ACCOUNT_NUMBER, CONF_DEVICE_ID, CONF_TOKEN, DOMAIN
from .energy import EonNextData

# Credentials, the account number, E.ON's IDs for the account's devices, and
# the car's name (it can be one the person chose). The make, model and battery
# size stay: they're what's useful when something doesn't work.
TO_REDACT = {
    CONF_API_KEY,
    CONF_TOKEN,
    CONF_ACCOUNT_NUMBER,
    CONF_DEVICE_ID,
    "accountNumber",
    "number",
    "id",
    "krakenflexDeviceId",
    "name",
    "title",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    data: EonNextData = hass.data[DOMAIN][entry.entry_id]
    tariffs = data.tariffs.data or {}
    return {
        "entry": async_redact_data(
            {
                "title": entry.title,
                "version": entry.version,
                "minor_version": entry.minor_version,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            TO_REDACT,
        ),
        "ev": _coordinator(data.ev),
        "tariffs": {
            **_coordinator(data.tariffs),
            # FuelTariff objects, as plain data (nothing in them to redact)
            "data": {fuel: asdict(t) if t else None for fuel, t in tariffs.items()},
        },
        "consumption": _coordinator(data.consumption),
        "charging_history": _coordinator(data.history) if data.history else None,
    }


def _coordinator(coordinator: DataUpdateCoordinator[Any]) -> dict[str, Any]:
    """A coordinator's health and its redacted data."""
    interval = coordinator.update_interval
    return {
        "last_update_success": coordinator.last_update_success,
        "last_exception": repr(coordinator.last_exception) if coordinator.last_exception else None,
        "update_interval_seconds": interval.total_seconds() if interval else None,
        "data": async_redact_data(coordinator.data, TO_REDACT),
    }
