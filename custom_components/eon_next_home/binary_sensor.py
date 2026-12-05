"""Binary sensor entities for E.ON Next EV Smart Charging."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ATTRIBUTION, DOMAIN, SMART_CONTROL_READY_STATES
from .coordinator import EonNextEVCoordinator, _ev_device, vehicle_link_problem
from .energy import EonNextData, EonNextTariffCoordinator
from .energy_entity import EonNextTariffEntity


def _smart_control_ready(data: dict[str, Any]) -> bool | None:
    """True when Kraken can smart-charge the EV now (at home, plugged in, controllable).

    None (unknown) when E.ON doesn't report a state, so automations can tell
    "not ready" apart from "no information".
    """
    device = _ev_device(data)
    state = (device.get("status") or {}).get("currentState")
    if not isinstance(state, str) or not state:
        return None
    return state.upper() in SMART_CONTROL_READY_STATES


def _planned_slots(data: dict[str, Any] | None) -> list[tuple[datetime, datetime]]:
    """E.ON's planned slots as (start, end), earliest first.

    Slots without a UTC offset are skipped: they can't be compared with an
    aware "now" or ready-by time.
    """
    slots = []
    for d in (data or {}).get("plannedDispatches") or []:
        start = dt_util.parse_datetime(d.get("start") or "")  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        end = dt_util.parse_datetime(d.get("end") or "")  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        if start and end and start.tzinfo and end.tzinfo:
            slots.append((start, end))
    return sorted(slots)


def _ready_by_after(moment: datetime, data: dict[str, Any] | None) -> datetime | None:
    """The first ready-by time after `moment`, in Home Assistant's time zone.

    Each day of the week has its own ready-by time in E.ON's schedules, so the
    days from `moment` onwards are tried in turn. None if E.ON holds no times.
    """
    by_day: dict[str, time] = {}
    for s in (_ev_device(data).get("preferences") or {}).get("schedules") or []:
        parsed = dt_util.parse_time((s or {}).get("time") or "")  # pragma: no mutate: parse_time("") and ("XXXX") are both None
        if parsed and s.get("dayOfWeek"):
            by_day[s["dayOfWeek"]] = parsed
    local = dt_util.as_local(moment)
    for offset in range(8):  # pragma: no mutate: 8 days already covers every weekday, including today's next week
        day = local.date() + timedelta(days=offset)
        ready = by_day.get(day.strftime("%A").upper())
        if ready is None:
            continue
        candidate = datetime.combine(day, ready, tzinfo=local.tzinfo)
        if candidate > moment:
            return candidate
    return None


@dataclass(frozen=True, kw_only=True)
class EonNextEVBinarySensorDescription(BinarySensorEntityDescription):
    """Binary sensor description with a value extractor callable."""

    value_fn: Callable[[dict[str, Any]], bool | None] = lambda _: None


BINARY_SENSOR_DESCRIPTIONS: tuple[EonNextEVBinarySensorDescription, ...] = (
    EonNextEVBinarySensorDescription(
        key="charger_connected",
        name="Charger Online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        # True when the Ohme charger has an active OCPP connection to E.ON Next's servers
        value_fn=lambda d: (d.get("ocppConnection") or {}).get("isConnected"),
    ),
    EonNextEVBinarySensorDescription(
        key="smart_charging_scheduled",
        name="Smart Charging Scheduled",
        icon="mdi:calendar-clock",
        # True when there are upcoming planned dispatch windows
        value_fn=lambda d: bool(d.get("plannedDispatches")),
    ),
    EonNextEVBinarySensorDescription(
        key="smart_control_ready",
        name="Ready For Smart Charging",
        icon="mdi:ev-plug-type2",
        # On when E.ON sees the car at home, plugged in and controllable - the
        # opposite of the app's "unplugged" - whether or not a slot is planned yet
        value_fn=_smart_control_ready,
    ),
    EonNextEVBinarySensorDescription(
        key="device_live",
        name="Smart Charge Device Active",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        # True when Kraken reports the device as Live
        value_fn=lambda d: (
            (d.get("registeredKrakenflexDevice") or {}).get("status", "").upper() == "LIVE"
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV and energy binary sensor entities."""
    data: EonNextData = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = [
        EonNextEVBinarySensor(data.ev, description)
        for description in BINARY_SENSOR_DESCRIPTIONS
    ]
    entities.append(EonNextSlotActiveBinarySensor(data.ev))
    entities.append(EonNextPlanLateBinarySensor(data.ev))
    entities.append(EonNextVehicleLinkProblemBinarySensor(data.ev))
    electricity = (data.tariffs.data or {}).get("electricity")
    if electricity and electricity.is_time_of_use:
        entities.append(EonNextOffPeakBinarySensor(data.tariffs))
    async_add_entities(entities)


class EonNextEVBinarySensor(CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity):
    """A binary sensor backed by coordinator data."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EonNextEVBinarySensorDescription

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        description: EonNextEVBinarySensorDescription,
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account_number}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool | None:
        """Return True if the condition is active."""
        if not self.coordinator.data:
            return None
        try:
            return self.entity_description.value_fn(self.coordinator.data)
        except (KeyError, TypeError):
            return None


class EonNextVehicleLinkProblemBinarySensor(
    CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity
):
    """On when E.ON reports a problem with its link to the car (alerts, lost
    connection or failed authorisation), so a broken link shows up before a
    night with no charging."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Vehicle Link Problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_vehicle_link_problem"
        self._attr_device_info = coordinator.device_info

    def _ev(self) -> dict[str, Any]:
        return _ev_device(self.coordinator.data)

    @property
    def is_on(self) -> bool | None:
        """Return True if E.ON reports a problem with the vehicle link."""
        ev = self._ev()
        if not ev:
            return None
        return vehicle_link_problem(ev) is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """E.ON's alert messages and whether the car can be re-authorised."""
        ev = self._ev()
        return {
            "details": vehicle_link_problem(ev),
            "alerts": [
                {"message": a.get("message"), "published_at": a.get("publishedAt")}
                for a in (ev.get("alerts") or [])
                if a
            ],
            "reauthentication_supported": (ev.get("reAuthenticationState") or {}).get("isEligible"),
        }


class EonNextSlotActiveBinarySensor(CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity):
    """On only while 'now' is inside one of E.ON's planned dispatch slots.

    The coordinator polls every few minutes, so this also schedules a refresh at
    each slot boundary so it switches on time.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_icon = "mdi:battery-clock"
    _attr_name = "Smart Charge Slot Active"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_slot_active"
        self._attr_device_info = coordinator.device_info
        self._unsub_boundary: CALLBACK_TYPE | None = None

    def _slots(self) -> list[tuple[datetime, datetime]]:
        return _planned_slots(self.coordinator.data)

    @property
    def is_on(self) -> bool | None:
        """Return True if now is inside a planned slot."""
        if not self.coordinator.data:
            return None
        now = dt_util.utcnow()
        return any(start <= now < end for start, end in self._slots())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The current slot's end and the next slot's start."""
        now = dt_util.utcnow()
        slots = self._slots()
        current = next(((s, e) for s, e in slots if s <= now < e), None)
        upcoming = next((s for s, _ in slots if s > now), None)
        return {
            "current_slot_end": current[1].isoformat() if current else None,
            "next_slot_start": upcoming.isoformat() if upcoming else None,
        }

    def _schedule_next_boundary(self) -> None:
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None
        now = dt_util.utcnow()
        times = [t for pair in self._slots() for t in pair if t > now]
        if times and self.hass:
            self._unsub_boundary = async_track_point_in_utc_time(self.hass, self._boundary_hit, min(times))

    @callback
    def _boundary_hit(self, _now: Any) -> None:
        self._unsub_boundary = None
        self.async_write_ha_state()
        self._schedule_next_boundary()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_next_boundary()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Schedule the first boundary once added."""
        await super().async_added_to_hass()
        self._schedule_next_boundary()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any pending boundary callback."""
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None
        await super().async_will_remove_from_hass()


class EonNextPlanLateBinarySensor(CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity):
    """On when E.ON's planned charging finishes after the car's ready-by time.

    The deadline is the first ready-by time after the plan's first slot starts
    (each day of the week can have its own), so a plan from 21:30 to 07:00
    against a 04:00 ready-by time is late, and so is what's left of it at 02:00.
    Off when nothing is planned; unknown when E.ON holds no ready-by times.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Smart Charge Plan Late"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_plan_late"
        self._attr_device_info = coordinator.device_info

    def _plan(self) -> tuple[datetime | None, datetime | None]:
        """(when the plan finishes, the ready-by time it has to meet)."""
        slots = _planned_slots(self.coordinator.data)
        if not slots:
            return None, None
        return max(end for _, end in slots), _ready_by_after(slots[0][0], self.coordinator.data)

    @property
    def is_on(self) -> bool | None:
        """Return True if the plan finishes after the ready-by time."""
        if not self.coordinator.data:
            return None
        plan_end, deadline = self._plan()
        if plan_end is None:
            return False
        if deadline is None:
            return None
        return plan_end > deadline

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """When the plan finishes, the ready-by time it's measured against, and how late it is."""
        plan_end, deadline = self._plan()
        late = (
            int((plan_end - deadline).total_seconds() // 60)
            if plan_end and deadline and plan_end > deadline
            else 0
        )
        return {
            "plan_end": plan_end.isoformat() if plan_end else None,
            "ready_by": deadline.isoformat() if deadline else None,
            "minutes_late": late,
        }


class EonNextOffPeakBinarySensor(EonNextTariffEntity, BinarySensorEntity):
    """On while the electricity rate is the tariff's cheapest (e.g. Next Drive 00:00–06:00)."""

    _attr_icon = "mdi:clock-time-twelve-outline"

    def __init__(self, coordinator: EonNextTariffCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator, "electricity", "off_peak")
        self._attr_name = "Electricity Off-Peak"

    @property
    def is_on(self) -> bool | None:
        """Return True during the cheapest rate window."""
        tariff = self.tariff
        if not tariff or tariff.off_peak_rate is None:
            return None
        rate = tariff.rate_at(dt_util.utcnow())
        return None if rate is None else rate <= tariff.off_peak_rate
