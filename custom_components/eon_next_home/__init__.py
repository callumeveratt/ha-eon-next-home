"""The E.ON Next Home integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import CONF_NAME_DEVICE_AFTER_VEHICLE, DOMAIN
from .coordinator import EonNextEVCoordinator, vehicle_link_issue_id
from .energy import EonNextConsumptionCoordinator, EonNextData, EonNextTariffCoordinator
from .history import EonNextChargingHistoryCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring an older config entry up to date.

    1.2 (minor version 2): the device used to be named after the car E.ON is
    linked to, renaming itself (and every entity's friendly name) when E.ON
    switched cars. New entries use a fixed name; entries made before keep the
    old behaviour so nothing of the user's is renamed.
    """
    if entry.version > 1:
        # Made by a newer version of the integration: can't be read safely
        return False
    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_NAME_DEVICE_AFTER_VEHICLE: True},
            minor_version=2,
        )
        _LOGGER.debug("Migrated E.ON Next entry %s to version 1.2", entry.entry_id)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up E.ON Next Home from a config entry."""
    coordinator = EonNextEVCoordinator(hass, entry)
    # The coordinator owns its HTTP session. Registered before the first
    # refresh because HA also runs unload callbacks when setup is retried.
    entry.async_on_unload(coordinator.async_close_session)
    entry.async_on_unload(
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, coordinator.async_close_session
        )
    )

    # Perform the first refresh. If this fails it raises and the entry is retried
    # later rather than silently adding entities with no data.
    await coordinator.async_config_entry_first_refresh()

    # Tariffs decide which energy entities exist (e.g. gas), so load them first too
    tariffs = EonNextTariffCoordinator(hass, coordinator)
    await tariffs.async_config_entry_first_refresh()

    consumption = EonNextConsumptionCoordinator(hass, entry, coordinator, tariffs)
    # Keep the statistics import running even if the "data up to" sensors are
    # disabled; a coordinator with no listeners stops polling.
    entry.async_on_unload(consumption.async_add_listener(_noop))
    # The first run may backfill months of readings, so don't hold up setup for it
    entry.async_create_background_task(
        hass, consumption.async_refresh(), f"{DOMAIN}_consumption_import"
    )

    # History is extra information, so don't hold up setup for it: its sensors
    # show unknown until the first answer, and a failure just retries on schedule
    history = EonNextChargingHistoryCoordinator(hass, coordinator)
    entry.async_create_background_task(
        hass, history.async_refresh(), f"{DOMAIN}_charging_history"
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = EonNextData(
        ev=coordinator, tariffs=tariffs, consumption=consumption, history=history
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload the entry whenever the user saves new options (e.g. scan interval).
    # Update listeners also fire when entry data changes, such as every token
    # refresh, so compare the options rather than reloading on every change.
    options = dict(entry.options)

    async def _async_reload_on_options_change(hass: HomeAssistant, entry: ConfigEntry) -> None:
        if dict(entry.options) != options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_reload_on_options_change))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear this entry's repair issue when the integration is removed."""
    ir.async_delete_issue(hass, DOMAIN, vehicle_link_issue_id(entry.entry_id))


@callback
def _noop() -> None:
    """Coordinator listener that does nothing."""
