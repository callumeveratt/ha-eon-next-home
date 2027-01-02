"""Each car's own device and controls, for accounts with two or more EVs.

E.ON Next can hold several cars on one account and smart-charges whichever is
plugged in. The integration's original EV entities follow one car (the one
E.ON is smart charging); with two or more cars, each also gets its own device here.

Each control writes to one car only, by its own E.ON device ID, using the same
E.ON calls as the integration's original controls (setDevicePreferences,
updateDeviceSmartControl, updateBoostCharge). Nothing here runs on its own: a
write only happens when the entity is changed by a person or automation.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import time
from typing import Any

import aiohttp
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    ATTRIBUTION,
    DOMAIN,
    MUTATION_BOOST_CHARGE,
    MUTATION_SMART_CONTROL,
)
from .coordinator import (
    EonNextEVCoordinator,
    _live,
    _schedules_of,
    describe_preferences,
    fleet_cars,
    not_applied,
)
from .energy import EonNextConfigEntry, offer

# Per-car devices first appear once the account has this many cars: with one,
# the original EV entities already cover it
MIN_CARS = 2

type CarList = list[dict[str, Any]]


def car_label(car: dict[str, Any], cars: CarList) -> str:
    """The car's make and model; numbered when another car has the same ones.

    Numbered in order of device ID, not the order E.ON lists the cars in: that
    order can change (a car added, or the followed car moved to the front), and
    a car's number shouldn't move to another car when it does.
    """
    base = " ".join(x for x in (car.get("make"), car.get("model")) if x) or "EV"
    same = sorted(
        str(c.get("id"))
        for c in cars
        if (" ".join(x for x in (c.get("make"), c.get("model")) if x) or "EV") == base
    )
    if len(same) < MIN_CARS or str(car.get("id")) not in same:
        return base
    return f"{base} {same.index(str(car.get('id'))) + 1}"


def _fleet_identifier(account: str, car: dict[str, Any]) -> tuple[str, str]:
    """Device registry identifier for a car's own device."""
    return (DOMAIN, f"{account}_fleet_{car['id']}")


def fleet_device_info(account: str, car: dict[str, Any], cars: CarList) -> DeviceInfo:
    """The full device of one car, the same from every entity on it.

    Every entity passes the name, make and model, so the device is named
    whichever platform loads first (entity IDs are made from its name).
    """
    return DeviceInfo(
        identifiers={_fleet_identifier(account, car)},
        name=f"E.ON {car_label(car, cars)}",
        manufacturer=car.get("make") or "E.ON Next",
        model=car.get("model"),
    )


@callback
def async_setup_fleet(
    entry: EonNextConfigEntry,
    add: AddEntitiesCallback,
    per_car: Callable[[dict[str, Any], CarList], Sequence[Entity]],
    account_wide: Callable[[], Sequence[Entity]] | None = None,
) -> None:
    """Add a platform's per-car entities now and for any car added later.

    Nothing is added until E.ON lists at least MIN_CARS cars. After every poll
    a car not yet seen gets its entities, so a second car added in the E.ON
    Next app appears without reloading the integration. If the account then
    drops to one car, that car keeps its entities (it already has a device), so
    anything built on them carries on working after a restart.
    """
    data = entry.runtime_data
    coordinator = data.ev
    added: set[str] = set()
    account_added = False

    def _has_device(car: dict[str, Any]) -> bool:
        # Looked up through the entry's own devices, as in coordinator.py:
        # async_get_device by identifier is deprecated
        identifier = _fleet_identifier(coordinator.account_number, car)
        return any(
            identifier in device.identifiers
            for device in dr.async_entries_for_config_entry(
                dr.async_get(coordinator.hass), entry.entry_id
            )
        )

    @callback
    def _add_new() -> None:
        nonlocal account_added
        cars = fleet_cars(coordinator.data)
        if len(cars) < MIN_CARS and not any(_has_device(car) for car in cars):
            return
        new: list[Entity] = []
        if account_wide is not None and not account_added:
            account_added = True
            new += account_wide()
        for car in cars:
            if car["id"] not in added:
                added.add(car["id"])
                new += per_car(car, cars)
        if new:
            add(offer(data, new))

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class _FleetEntity(CoordinatorEntity[EonNextEVCoordinator]):
    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        car: dict[str, Any],
        cars: CarList,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._car_id = car["id"]
        account = coordinator.account_number
        self._attr_unique_id = f"{account}_fleet_{self._car_id}_{key}"
        self._attr_device_info = fleet_device_info(account, car, cars)

    def _car(self) -> dict[str, Any] | None:
        return next(
            (c for c in fleet_cars(self.coordinator.data) if c["id"] == self._car_id),
            None,
        )

    @property
    def available(self) -> bool:
        return super().available and self._car() is not None

    def _prefs(self) -> dict[str, Any]:
        return describe_preferences(_schedules_of(self._car() or {}))


class FleetTargetCharge(_FleetEntity, NumberEntity):
    """One car's target charge."""

    _attr_name = "Target Charge"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 10
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-charging-80"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "target_charge")

    @property
    def native_value(self) -> float | None:
        return self._prefs()["target_charge"]

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_device_preferences(
            self._car_id, target_soc=int(value)
        )
        # E.ON re-plans after a change; pick the new slots up
        await self.coordinator.async_request_refresh()


class FleetReadyBy(_FleetEntity, TimeEntity):
    """One car's ready-by time."""

    _attr_name = "Ready By"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-check-outline"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "ready_by")

    @property
    def native_value(self) -> time | None:
        value = self._prefs()["ready_by"]
        try:
            return time.fromisoformat(value) if value else None
        except ValueError:
            return None

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.async_set_device_preferences(
            self._car_id, ready_by=value.strftime("%H:%M")
        )
        # E.ON re-plans after a change; pick the new slots up
        await self.coordinator.async_request_refresh()


class _FleetSwitch(_FleetEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        car: dict[str, Any],
        cars: CarList,
        key: str,
    ) -> None:
        super().__init__(coordinator, car, cars, key)
        self._optimistic_on: bool | None = None

    @property
    def assumed_state(self) -> bool:
        return self._optimistic_on is not None

    def _handle_coordinator_update(self) -> None:
        self._optimistic_on = None
        super()._handle_coordinator_update()

    async def _mutate(self, query: str, action: str, on: bool, what: str) -> None:
        self._optimistic_on = on
        self.async_write_ha_state()
        try:
            await self.coordinator.async_graphql_mutation(
                query, {"deviceId": self._car_id, "action": action}
            )
        except (HomeAssistantError, aiohttp.ClientError, TimeoutError) as err:
            self._optimistic_on = None
            self.async_write_ha_state()
            raise HomeAssistantError(f"Couldn't {what}: {err}") from err
        await self.coordinator.async_request_refresh()


class FleetSmartCharging(_FleetSwitch):
    """ON = E.ON plans this car's charging; OFF = suspended for this car."""

    _attr_name = "Smart Charging"
    _attr_icon = "mdi:ev-station"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "smart_charging")

    @property
    def is_on(self) -> bool | None:
        if self._optimistic_on is not None:
            return self._optimistic_on
        suspended = ((self._car() or {}).get("status") or {}).get("isSuspended")
        return None if not isinstance(suspended, bool) else not suspended

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_SMART_CONTROL, "UNSUSPEND", True, "resume smart charging"
        )
        # This car's own switch now says what's wanted, not the account's
        self.coordinator.forget_pause(self._car_id)

    async def async_turn_off(self, **kwargs: Any) -> None:
        # Before sending: E.ON may make the change and the answer be lost, and
        # the account's switch mustn't then resume this car
        record = self.coordinator.pause_record(self._car_id)
        self.coordinator.forget_pause(self._car_id)
        try:
            await self._mutate(
                MUTATION_SMART_CONTROL, "SUSPEND", False, "suspend smart charging"
            )
        except HomeAssistantError as err:
            if record is not None and not_applied(err.__cause__):
                self.coordinator.set_pause(self._car_id, record)
            raise


class FleetBoostCharge(_FleetSwitch):
    """ON = charge this car now at full power; OFF = cancel the boost."""

    _attr_name = "Boost Charge"
    _attr_icon = "mdi:battery-charging-100"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "boost_charge")

    @property
    def is_on(self) -> bool | None:
        if self._optimistic_on is not None:
            return self._optimistic_on
        car = self._car()
        if car is None:
            return None
        # A plan kept from an earlier poll can hold a boost that's now over
        return any(
            (s.get("type") or "").upper() == "BOOST"
            for s in _live(car.get("plan") or [], dt_util.utcnow())
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_BOOST_CHARGE, "BOOST", True, "start the boost charge"
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_BOOST_CHARGE, "CANCEL", False, "cancel the boost charge"
        )
