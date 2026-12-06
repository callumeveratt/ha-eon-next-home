"""The E.ON Next Home integration."""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_READY_BY,
    ATTR_TARGET_CHARGE,
    DOMAIN,
    SERVICE_REPLAN,
    SERVICE_SET_CHARGE_PREFERENCES,
)
from .coordinator import EonNextEVCoordinator, vehicle_link_issue_id
from .energy import (
    EonNextConsumptionCoordinator,
    EonNextData,
    EonNextTariffCoordinator,
    legacy_energy_identifier,
)
from .history import EonNextChargingHistoryCoordinator
from .meter_info import EonNextMeterInfoCoordinator

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

def _in_steps_of_5(value: int) -> int:
    """The target charge moves in 5% steps, as the entity and the action's slider do."""
    if value % 5:
        raise vol.Invalid(f"target_charge must be a multiple of 5, not {value}")
    return value


SET_CHARGE_PREFERENCES_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Optional(ATTR_TARGET_CHARGE): vol.All(
                vol.Coerce(int), vol.Range(min=10, max=100), _in_steps_of_5
            ),
            vol.Optional(ATTR_READY_BY): cv.time,
        }
    ),
    cv.has_at_least_one_key(ATTR_TARGET_CHARGE, ATTR_READY_BY),
)
REPLAN_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions (once, for every account)."""

    async def _set_charge_preferences(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator_for(hass, call)
        ready_by = call.data.get(ATTR_READY_BY)
        held = await coordinator.async_set_charge_preferences(
            target_soc=call.data.get(ATTR_TARGET_CHARGE),
            ready_by=ready_by.strftime("%H:%M") if ready_by else None,
        )
        # E.ON re-plans after a change; pick the new slots up
        await coordinator.async_request_refresh()
        return held

    async def _replan(call: ServiceCall) -> ServiceResponse:
        return await _coordinator_for(hass, call).async_replan()

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        _set_charge_preferences,
        schema=SET_CHARGE_PREFERENCES_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REPLAN,
        _replan,
        schema=REPLAN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


def _coordinator_for(hass: HomeAssistant, call: ServiceCall) -> EonNextEVCoordinator:
    """The EV coordinator an action is for: the one named, or the only one loaded."""
    loaded = hass.data.get(DOMAIN) or {}
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id:
        if entry_id not in loaded:
            raise ServiceValidationError(
                f"E.ON Next account {entry_id} isn't set up or hasn't finished loading"
            )
        return loaded[entry_id].ev
    if not loaded:
        raise ServiceValidationError("E.ON Next isn't set up or hasn't finished loading")
    if len(loaded) > 1:
        raise ServiceValidationError(
            "More than one E.ON Next account is set up; choose one with config_entry_id"
        )
    return next(iter(loaded.values())).ev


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

    # Accounts without an EV (energy-only customers) have no history to fetch
    history = None
    if not coordinator.has_ev:
        # The EV entities are only created when an EV exists, so reload once one
        # shows up. The listener also keeps the EV coordinator polling.
        reloading = False

        @callback
        def _reload_when_ev_appears() -> None:
            nonlocal reloading
            if coordinator.has_ev and not reloading:
                reloading = True
                _LOGGER.info("An EV has appeared on the account; reloading to add its entities")
                hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))

        entry.async_on_unload(coordinator.async_add_listener(_reload_when_ev_appears))
    else:
        # History is extra information, so don't hold up setup for it: its sensors
        # show unknown until the first answer, and a failure just retries on schedule
        history = EonNextChargingHistoryCoordinator(hass, coordinator)
        entry.async_create_background_task(
            hass, history.async_refresh(), f"{DOMAIN}_charging_history"
        )

    # Meter details only describe the meter devices, so a failure doesn't stop
    # setup. It is awaited so the devices start with their make and model.
    meter_info = EonNextMeterInfoCoordinator(hass, entry, coordinator, tariffs)
    await meter_info.async_refresh()
    # The daily refresh keeps the meter devices current, so it runs even when
    # no entity listens to it
    entry.async_on_unload(meter_info.async_add_listener(_noop))

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = EonNextData(
        ev=coordinator,
        tariffs=tariffs,
        consumption=consumption,
        history=history,
        meter_info=meter_info,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _remove_legacy_energy_device(hass, entry, coordinator.account_number)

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
def _remove_legacy_energy_device(
    hass: HomeAssistant, entry: ConfigEntry, account_number: str
) -> None:
    """Remove the single energy device older versions used.

    Its entities now belong to the electricity and gas meter devices: they move
    across when the platforms add them, keeping their entity ids and history.
    Runs after the platforms are set up, so anything of ours still on the device
    is no longer created by this version and is removed with it.
    """
    devices = dr.async_get(hass)
    identifier = legacy_energy_identifier(account_number)
    device = next(
        (
            d
            for d in dr.async_entries_for_config_entry(devices, entry.entry_id)
            if identifier in d.identifiers
        ),
        None,
    )
    if device is None:
        return
    entities = er.async_get(hass)
    leftovers = er.async_entries_for_device(entities, device.id, include_disabled_entities=True)
    if any(e.platform != DOMAIN for e in leftovers):
        # Another integration's entity is attached; leave the device alone
        return
    for entity in leftovers:
        entities.async_remove(entity.entity_id)
    # Also clears any device still linked to it through via_device_id
    devices.async_remove_device(device.id)


@callback
def _noop() -> None:
    """Coordinator listener that does nothing."""
