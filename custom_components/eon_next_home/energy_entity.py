"""Shared base for entities backed by E.ON Next tariff and meter data."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ATTRIBUTION, DISPATCH_TYPE_SOURCES
from .coordinator import EonNextEVCoordinator
from .energy import EonNextTariffCoordinator, FuelTariff


class EonNextTariffEntity(CoordinatorEntity[EonNextTariffCoordinator]):
    """An entity for one fuel's tariff that updates when the rate window changes."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: EonNextTariffCoordinator, fuel: str, key: str
    ) -> None:
        """Initialise the entity."""
        super().__init__(coordinator)
        self.fuel = fuel
        self._attr_unique_id = f"{coordinator.account_number}_{fuel}_{key}"
        self._attr_device_info = coordinator.meter_device_info(fuel)
        self._unsub_boundary: CALLBACK_TYPE | None = None

    @property
    def tariff(self) -> FuelTariff | None:
        """The fuel's active tariff."""
        return (self.coordinator.data or {}).get(self.fuel)

    @property
    def available(self) -> bool:
        """Unavailable if the fuel's tariff has gone (e.g. supply ended)."""
        return super().available and self.tariff is not None

    async def async_added_to_hass(self) -> None:
        """Start tracking rate window boundaries."""
        await super().async_added_to_hass()
        self._schedule_boundary()

    async def async_will_remove_from_hass(self) -> None:
        """Stop tracking rate window boundaries."""
        self._cancel_boundary()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Re-plan the next boundary whenever the rates are refreshed."""
        self._schedule_boundary()
        super()._handle_coordinator_update()

    @callback
    def _cancel_boundary(self) -> None:
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None

    @callback
    def _schedule_boundary(self) -> None:
        """Wake up when the current rate window ends."""
        self._cancel_boundary()
        tariff = self.tariff
        if not tariff or not tariff.windows:
            return
        now = dt_util.utcnow()
        next_change = min(
            (t for w in tariff.windows for t in (w.start, w.end) if t > now),
            default=None,
        )
        if next_change:
            self._unsub_boundary = async_track_point_in_utc_time(
                self.hass, self._at_boundary, next_change
            )

    @callback
    def _at_boundary(self, _now: datetime) -> None:
        self._unsub_boundary = None
        self._schedule_boundary()
        self.async_write_ha_state()


def smart_slots(
    ev_data: dict[str, Any] | None, smart_only: bool = True
) -> list[tuple[datetime, datetime]]:
    """E.ON's planned charging slots as (start, end), earliest first.

    With smart_only (the default), boost slots are left out: E.ON bills boost
    charging at the normal rate, so only smart-charging slots make the home's
    rate cheap. smart_only=False gives every planned slot, boost included (the
    Smart Charge Slot Active and Plan Late sensors). Slots without a UTC
    offset are skipped, as they can't be placed in time.
    """
    slots = []
    for d in (ev_data or {}).get("plannedDispatches") or []:
        if (
            smart_only
            and ((d.get("meta") or {}).get("source")) != DISPATCH_TYPE_SOURCES["SMART"]
        ):
            continue
        start = dt_util.parse_datetime(
            d.get("start") or ""
        )  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        end = dt_util.parse_datetime(
            d.get("end") or ""
        )  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        if start and end and start.tzinfo and end.tzinfo:
            slots.append((start, end))
    return sorted(slots)


class EonNextCheapRateEntity(EonNextTariffEntity):
    """An electricity tariff entity that also knows about smart-charging slots.

    On Next Drive Smart, E.ON bills the whole home at the off-peak rate while
    one of its smart-charging slots is running, as well as in the overnight
    off-peak window. So these entities follow the EV coordinator too, and
    wake at each slot's start and end as well as at each rate change.
    """

    def __init__(
        self, coordinator: EonNextTariffCoordinator, ev: EonNextEVCoordinator, key: str
    ) -> None:
        """Initialise the entity."""
        super().__init__(coordinator, "electricity", key)
        self._ev = ev
        self._unsub_slot: CALLBACK_TYPE | None = (
            None  # pragma: no mutate: None and "" are both falsy
        )
        self._removed = False

    def cheap_reason(self) -> str | None:
        """Why electricity is cheap right now: "off_peak", "smart_charge_slot" or None.

        Off-peak wins when both apply. None if the tariff has no off-peak rate.
        A smart slot only counts while E.ON's plan is being read: once the EV
        updates are failing (past the blips they ride out), the last plan read
        may have changed since, so only the tariff's own off-peak hours count.
        """
        tariff = self.tariff
        if not tariff or tariff.off_peak_rate is None:
            return None
        now = dt_util.utcnow()
        rate = tariff.rate_at(now)
        if rate is not None and rate <= tariff.off_peak_rate:
            return "off_peak"
        if self._ev.last_update_success and any(
            start <= now < end for start, end in smart_slots(self._ev.data)
        ):
            return "smart_charge_slot"
        return None

    def cheap_periods(self) -> list[tuple[datetime, datetime]]:
        """The current and coming unbroken stretches at the off-peak rate.

        The tariff's off-peak windows and E.ON's smart-charging slots, merged
        where they overlap or meet, earliest first, by the same rules as
        cheap_reason (slots only while E.ON's plan is being read). They only
        go as far as the rates E.ON has published (today and tomorrow on a
        half-hourly tariff) and the slots it has planned, and not past the end
        of the tariff agreement.
        """
        tariff = self.tariff
        off_peak = tariff.off_peak_rate if tariff else None
        if tariff is None or off_peak is None:
            return []
        now = dt_util.utcnow()
        spans = [(w.start, w.end) for w in tariff.windows if w.rate <= off_peak]
        if self._ev.last_update_success:
            spans += smart_slots(self._ev.data)
        # Not past the end of the agreement: the rate after it isn't known
        ends = tariff.ends
        spans = [
            (start, min(end, ends) if ends else end)
            for start, end in spans
            if not (ends and start >= ends)
        ]
        # A slot with no length (or one ending before it starts) never counts
        spans = [(start, end) for start, end in spans if end > now and start < end]
        merged: list[tuple[datetime, datetime]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged

    async def async_added_to_hass(self) -> None:
        """Follow the EV coordinator's plan as well as the tariff."""
        await super().async_added_to_hass()
        self.async_on_remove(self._ev.async_add_listener(self._ev_updated))
        self._schedule_slot()

    async def async_will_remove_from_hass(self) -> None:
        """Stop tracking slot boundaries."""
        # An EV update already on its way (one that reloads the entry, say)
        # mustn't set a new wake-up once this has gone
        self._removed = True
        self._cancel_slot()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """A tariff refresh can bring the agreement's end: wake for it too."""
        self._schedule_slot()
        super()._handle_coordinator_update()

    @callback
    def _ev_updated(self) -> None:
        self._schedule_slot()
        self.async_write_ha_state()

    @callback
    def _cancel_slot(self) -> None:
        if self._unsub_slot:
            self._unsub_slot()
            self._unsub_slot = None

    @callback
    def _schedule_slot(self) -> None:
        """Wake up at the next smart slot's start or end, or the agreement's end."""
        self._cancel_slot()
        if self._removed:
            return
        now = dt_util.utcnow()
        # The agreement's end too: Cheap Until stops there (see cheap_periods)
        ends = self.tariff.ends if self.tariff else None
        next_change = min(
            (
                t
                for t in (
                    *(t for pair in smart_slots(self._ev.data) for t in pair),
                    ends,
                )
                if t and t > now
            ),
            default=None,
        )
        if next_change:
            self._unsub_slot = async_track_point_in_utc_time(
                self.hass, self._at_slot_boundary, next_change
            )

    @callback
    def _at_slot_boundary(self, _now: datetime) -> None:
        self._unsub_slot = None
        self._schedule_slot()
        self.async_write_ha_state()
