"""Sensor entities for E.ON Next EV Smart Charging."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ATTRIBUTION, DISPATCH_TYPE_SOURCES, DOMAIN
from .coordinator import EonNextEVCoordinator, _ev_device
from .energy import (
    CURRENCY,
    EonNextConsumptionCoordinator,
    EonNextData,
    EonNextTariffCoordinator,
    FuelTariff,
)
from .energy_entity import EonNextCheapRateEntity, EonNextTariffEntity
from .history import EonNextChargingHistoryCoordinator


@dataclass(frozen=True, kw_only=True)
class EonNextEVSensorDescription(SensorEntityDescription):
    """Sensor description with a value extractor callable."""

    value_fn: Callable[[dict[str, Any]], Any] = lambda _: None
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None


def _dispatches(data: dict) -> list[dict]:
    return data.get("plannedDispatches") or []


def _slot_kwh(delta: Any) -> float | None:
    """kWh for one slot, or None if the value is missing or not numeric."""
    try:
        return round(abs(float(delta)), 2)
    except (TypeError, ValueError):
        return None


def _dispatch_attrs(data: dict) -> dict[str, Any]:
    """Every planned dispatch slot, not just the first start and last end."""
    slots = [
        {
            "start": d.get("start"),
            "end": d.get("end"),
            "energy_kwh": _slot_kwh(d.get("delta")),
            "source": (d.get("meta") or {}).get("source"),
        }
        for d in _dispatches(data)
    ]
    return {"slot_count": len(slots), "slots": slots}


def _flex(data: dict) -> dict:
    return data.get("registeredKrakenflexDevice") or {}


def _device_state(data: dict) -> str | None:
    """Kraken's SmartFlexDeviceState for the EV, lower-cased (e.g. smart_control_capable)."""
    state = (_ev_device(data).get("status") or {}).get("currentState")
    return state.lower() if isinstance(state, str) and state else None


def _device_state_attrs(data: dict) -> dict[str, Any]:
    return {"suspended": (_ev_device(data).get("status") or {}).get("isSuspended")}


SENSOR_DESCRIPTIONS: tuple[EonNextEVSensorDescription, ...] = (
    # ── Live status ──────────────────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="smart_charge_status",
        name="Smart Charge Status",
        icon="mdi:ev-station",
        value_fn=lambda d: _flex(d).get("status"),
    ),
    EonNextEVSensorDescription(
        # What E.ON's app shows: e.g. smart_control_capable (plugged in, nothing
        # scheduled), smart_control_in_progress, smart_control_not_available
        # (away or unplugged), lost_connection. Unknown if E.ON doesn't report it.
        key="smart_charge_state",
        name="Smart Charge State",
        icon="mdi:ev-plug-type2",
        value_fn=_device_state,
        attrs_fn=_device_state_attrs,
    ),
    EonNextEVSensorDescription(
        key="vehicle_name",
        name="Vehicle",
        icon="mdi:car-electric",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _ev_device(d).get("name"),
    ),
    # ── Next planned dispatch ─────────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="next_dispatch_start",
        name="Smart Charge Window Start",
        icon="mdi:clock-start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: (
            datetime.fromisoformat(disp[0]["start"])
            if (disp := _dispatches(d))
            else None
        ),
        attrs_fn=_dispatch_attrs,
    ),
    EonNextEVSensorDescription(
        key="next_dispatch_end",
        name="Smart Charge Window End",
        icon="mdi:clock-end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: (
            datetime.fromisoformat(disp[-1]["end"])
            if (disp := _dispatches(d))
            else None
        ),
    ),
    EonNextEVSensorDescription(
        key="next_dispatch_kwh",
        name="Smart Charge Energy",
        icon="mdi:battery-charging",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda d: (
            round(sum(abs(float(x["delta"])) for x in disp if x.get("delta")), 2)
            if (disp := _dispatches(d))
            else None
        ),
    ),
    # ── Hardware info (diagnostic) ────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="battery_capacity",
        name="Battery Capacity",
        icon="mdi:battery",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (
            float(v) if (v := _flex(d).get("vehicleBatterySizeInKwh")) else None
        ),
    ),
    EonNextEVSensorDescription(
        key="charger_power",
        name="Charger Max Power",
        icon="mdi:lightning-bolt",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (
            float(v) if (v := _flex(d).get("chargePointPowerInKw")) else None
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV and energy sensor entities."""
    data: EonNextData = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []
    if data.ev.has_ev:
        entities += [
            EonNextEVSensor(data.ev, description) for description in SENSOR_DESCRIPTIONS
        ]
    if data.history is not None:
        entities += [
            EonNextLastSessionSensor(data.history, data.ev),
            EonNextCharged24hSensor(data.history, data.ev),
        ]
    for fuel in data.consumption.fuels:
        entities += [
            EonNextRateSensor(data.tariffs, fuel),
            EonNextStandingChargeSensor(data.tariffs, fuel),
            EonNextDataUpToSensor(data.consumption, fuel),
        ]
    electricity = (data.tariffs.data or {}).get("electricity")
    if electricity and electricity.off_peak_rate is not None:
        # Only with a cheaper rate to fall back on, like Electricity Cheap Rate
        entities.append(EonNextEffectiveRateSensor(data.tariffs, data.ev))
    if electricity and data.ev.has_ev:
        entities.append(EonNextPlannedCostSensor(data.tariffs, data.ev))
    async_add_entities(entities)


class EonNextEVSensor(CoordinatorEntity[EonNextEVCoordinator], SensorEntity):
    """A sensor that reads its value from the coordinator data."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EonNextEVSensorDescription

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        description: EonNextEVSensorDescription,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account_number}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> Any:
        """Return the current sensor value."""
        if not self.coordinator.data:
            return None
        try:
            return self.entity_description.value_fn(self.coordinator.data)
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Extra attributes (the full slot list on the window-start sensor)."""
        fn = self.entity_description.attrs_fn
        if fn is None or not self.coordinator.data:
            return None
        try:
            return fn(self.coordinator.data)
        except (KeyError, TypeError, ValueError):
            return None


# ── Energy ─────────────────────────────────────────────────────────────────────


class EonNextRateSensor(EonNextTariffEntity, SensorEntity):
    """The unit rate that applies right now, in GBP/kWh."""

    _attr_icon = "mdi:currency-gbp"
    _attr_native_unit_of_measurement = f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: EonNextTariffCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "current_rate")
        self._attr_name = f"{fuel.capitalize()} Current Rate"

    @property
    def native_value(self) -> float | None:
        """Return the rate for the current time."""
        return self.tariff.rate_at(dt_util.utcnow()) if self.tariff else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Tariff details and the upcoming time-of-use windows."""
        tariff = self.tariff
        if not tariff:
            return None
        now = dt_util.utcnow()
        attrs: dict[str, Any] = {
            "tariff_name": tariff.display_name,
            "tariff_code": tariff.tariff_code,
            "product_code": tariff.product_code,
        }
        if tariff.windows:
            current = tariff.window_at(now)
            later = [w for w in tariff.upcoming(now) if w.start >= (current.end if current else now)]
            attrs.update(
                {
                    "current_rate_ends": current.end.isoformat() if current else None,
                    "next_rate": later[0].rate if later else None,
                    "off_peak_rate": tariff.off_peak_rate,
                    "rates": [
                        {"start": w.start.isoformat(), "end": w.end.isoformat(), "rate": w.rate}
                        for w in tariff.upcoming(now)
                    ],
                }
            )
        return attrs


class EonNextStandingChargeSensor(EonNextTariffEntity, SensorEntity):
    """The daily standing charge, in GBP/day."""

    _attr_icon = "mdi:cash-clock"
    _attr_native_unit_of_measurement = f"{CURRENCY}/day"
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: EonNextTariffCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "standing_charge")
        self._attr_name = f"{fuel.capitalize()} Standing Charge"

    @property
    def native_value(self) -> float | None:
        """Return the standing charge."""
        return self.tariff.standing_charge if self.tariff else None


class EonNextDataUpToSensor(CoordinatorEntity[EonNextConsumptionCoordinator], SensorEntity):
    """The end of the latest half-hour E.ON Next has supplied a reading for."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:meter-electric"

    def __init__(self, coordinator: EonNextConsumptionCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self.fuel = fuel
        self._attr_name = f"{fuel.capitalize()} Readings Up To"
        self._attr_unique_id = f"{coordinator.account_number}_{fuel}_readings_up_to"
        self._attr_device_info = coordinator.device_info
        if fuel == "gas":
            self._attr_icon = "mdi:meter-gas"

    @property
    def native_value(self) -> datetime | None:
        """Return when the latest reading ends."""
        return (self.coordinator.data or {}).get(self.fuel)


class _EonNextHistorySensor(CoordinatorEntity[EonNextChargingHistoryCoordinator], SensorEntity):
    """Base for sensors fed by the charging history coordinator (EV device)."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _key = ""

    def __init__(
        self,
        coordinator: EonNextChargingHistoryCoordinator,
        ev: EonNextEVCoordinator,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{ev.account_number}_{self._key}"
        self._attr_device_info = ev.device_info


class EonNextLastSessionSensor(_EonNextHistorySensor):
    """Energy added in the most recent finished charging session.

    E.ON only lists a session once it has ended, and records brief connections
    that added nothing (plugging in, a test start) as sessions too. Those would
    hide the real last charge, so the state is the latest session that added
    energy; every session is still in recent_sessions.
    """

    _attr_name = "Last Charging Session"
    _attr_icon = "mdi:ev-station"
    _key = "last_charging_session"
    # Up to ten sessions: useful to look at, not worth a copy per state change
    _unrecorded_attributes = frozenset({"recent_sessions"})

    def _sessions(self) -> list[dict[str, Any]]:
        return (self.coordinator.data or {}).get("sessions") or []

    def _latest(self) -> dict[str, Any]:
        sessions = self._sessions()
        return next((s for s in sessions if s.get("energy_kwh")), sessions[0] if sessions else {})

    @property
    def native_value(self) -> float | None:
        """Return the kWh added in the latest session that added any."""
        return self._latest().get("energy_kwh")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Start, end and state-of-charge figures, plus the recent sessions."""
        sessions = self._sessions()
        latest = self._latest()
        return {
            "start": latest.get("start"),
            "end": latest.get("end"),
            "soc_change": latest.get("soc_change"),
            "soc_final": latest.get("soc_final"),
            "recent_sessions": sessions,
        }


class EonNextCharged24hSensor(_EonNextHistorySensor):
    """Energy E.ON delivered in completed smart-charge slots over the last 24 h."""

    _attr_name = "Charged Last 24 Hours"
    _attr_icon = "mdi:battery-clock"
    _key = "charged_last_24h"
    _unrecorded_attributes = frozenset({"slots"})

    @property
    def native_value(self) -> float | None:
        """Return the kWh delivered in completed slots in the last 24 hours."""
        completed = (self.coordinator.data or {}).get("completed")
        return completed.get("total_kwh") if completed else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Every completed slot, with where the car was (at_home / away)."""
        completed = (self.coordinator.data or {}).get("completed") or {}
        return {"slots": completed.get("slots") or []}


class EonNextEffectiveRateSensor(EonNextCheapRateEntity, SensorEntity):
    """The electricity rate the whole home is actually paying right now.

    The same as Electricity Current Rate, except while one of E.ON's
    smart-charging slots is running: then it's the off-peak rate, which E.ON
    charges for the whole home on Next Drive Smart. Use it to price usage.
    """

    _attr_icon = "mdi:currency-gbp"
    _attr_native_unit_of_measurement = f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: EonNextTariffCoordinator, ev: EonNextEVCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, ev, "effective_rate")
        self._attr_name = "Electricity Effective Rate"

    @property
    def native_value(self) -> float | None:
        """Return the rate being charged now."""
        tariff = self.tariff
        if not tariff:
            return None
        if self.cheap_reason() == "smart_charge_slot":
            return tariff.off_peak_rate
        return tariff.rate_at(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why the rate is what it is: "off_peak", "smart_charge_slot" or None."""
        return {"reason": self.cheap_reason()}


class EonNextPlannedCostSensor(EonNextCheapRateEntity, SensorEntity):
    """What E.ON's planned charging will cost, at the rates it will be billed at.

    Smart-charging slots are priced at the off-peak rate, which E.ON bills on
    Next Drive Smart while one runs (as Electricity Effective Rate does); other
    slots (boost, test) at the rate in force while they run. Only the car's
    charge is priced, not the rest of the home. Unknown if any slot can't be
    priced, rather than a total that leaves it out.
    """

    _attr_icon = "mdi:cash-clock"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = CURRENCY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EonNextTariffCoordinator, ev: EonNextEVCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, ev, "smart_charge_planned_cost")
        self._attr_name = "Smart Charge Planned Cost"
        # With the other Smart Charge sensors, on the car's device
        self._attr_device_info = ev.device_info

    @property
    def available(self) -> bool:
        """Unavailable while either the tariff or the plan can't be read."""
        return super().available and self._ev.last_update_success

    def _slots(self) -> list[dict[str, Any]] | None:
        tariff = self.tariff
        if not tariff or self._ev.data is None:
            return None
        return [_priced(tariff, d) for d in _dispatches(self._ev.data)]

    @property
    def native_value(self) -> float | None:
        """The planned slots' total cost; 0 with nothing planned."""
        slots = self._slots()
        if slots is None or any(s["cost"] is None for s in slots):
            return None
        return round(sum(s["cost"] for s in slots), 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Each slot with the rate it's priced at and its cost."""
        return {"slots": self._slots() or []}


def _priced(tariff: FuelTariff, dispatch: dict[str, Any]) -> dict[str, Any]:
    """One planned slot with its rate (GBP/kWh) and cost (GBP), None if unknown."""
    source = (dispatch.get("meta") or {}).get("source")
    start = dt_util.parse_datetime(dispatch.get("start") or "")  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    end = dt_util.parse_datetime(dispatch.get("end") or "")  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    kwh = _slot_kwh(dispatch.get("delta"))
    rate = None
    if start and end and start.tzinfo and end.tzinfo:
        if source == DISPATCH_TYPE_SOURCES["SMART"] and tariff.off_peak_rate is not None:
            rate = tariff.off_peak_rate
        else:
            rate = _average_rate(tariff, start, end)
    return {
        "start": dispatch.get("start"),
        "end": dispatch.get("end"),
        "energy_kwh": kwh,
        "source": source,
        "rate": rate,
        "cost": round(kwh * rate, 2) if kwh is not None and rate is not None else None,
    }


def _average_rate(tariff: FuelTariff, start: datetime, end: datetime) -> float | None:
    """The rate from start to end, weighted by time if it changes part-way.

    Assumes the car charges at a steady rate through the slot. None if the
    rate isn't known for any part of it.
    """
    if end <= start:
        return tariff.rate_at(start)
    cuts = sorted(
        {start, end, *(t for w in tariff.windows for t in (w.start, w.end) if start < t < end)}  # pragma: no mutate: start and end are in the set anyway
    )
    total = 0.0
    for a, b in pairwise(cuts):
        rate = tariff.rate_at(a)
        if rate is None:
            return None
        total += rate * (b - a).total_seconds()
    # Rates are kept to 7 places, like the tariff's own
    return round(total / (end - start).total_seconds(), 7)
