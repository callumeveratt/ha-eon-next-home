"""DataUpdateCoordinator for E.ON Next EV Smart Charging."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .auth import (
    InvalidAuthError,
    async_check_response,
    async_obtain_token,
    async_post,
    create_session,
    is_edge_block,
)
from .const import (
    ADAPTIVE_BUSY_MINUTES,
    CONF_ACCOUNT_NUMBER,
    CONF_ADAPTIVE_POLLING,
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    CONF_PAUSED_VEHICLES,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    CONF_UNCONFIRMED_PAUSES,
    DEFAULT_READY_BY,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TARGET_SOC,
    DEVICE_NAME,
    DISPATCH_TYPE_SOURCES,
    DOMAIN,
    EVENT_PLAN_CHANGED,
    EVENT_PREFERENCES_CHANGED,
    ISSUE_VEHICLE_LINK,
    MIN_SCAN_INTERVAL,
    MUTATION_SET_DEVICE_PREFS,
    PAUSE_CONFIRM_SECONDS,
    PLAN_CHECK_SECONDS,
    PLAN_CHECKS,
    QUERY_DEVICE_PREFERENCES,
    QUERY_DISPATCHES,
    QUERY_EV_DATA,
    QUERY_EV_DATA_NO_OCPP,
    QUERY_EV_DATA_WITH_DISPATCHES,
    QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP,
    SMART_CONTROL_CAPABLE,
    SMART_CONTROL_MANAGED_STATES,
    SMART_CONTROL_NOT_AVAILABLE,
    SMART_CONTROL_OFF,
    VEHICLE_LINK_BROKEN_STATES,
    WEEKDAYS,
    WEEKEND,
)

_LOGGER = logging.getLogger(__name__)

# What Kraken answers when the account has no EV or smart charger. Also seen
# for a moment while E.ON switches which car it smart-charges.
NO_DEVICE_ERROR = "Unable to find device for given account"

# What Kraken answers when it's asked too often, e.g. during a burst of
# preference writes and their read-backs
RATE_LIMIT_ERROR = "Too many requests"

# After the CDN keeps refusing requests, stop polling for this long so a block
# can lapse instead of being fed
EDGE_BLOCK_BACKOFF = 3600  # seconds

# hass.data key holding {entry_id: time.monotonic() deadline}. The pause lives
# here, not on the coordinator, because a failed setup is retried with a new
# coordinator and would otherwise forget it and hit the CDN again at once.
_EDGE_BLOCK_KEY = f"{DOMAIN}_edge_block_until"

# E.ON has always shown a write by the first read-back; wait this long before
# the one second look, in case its servers are briefly behind
CONFIRM_RETRY_DELAY = 3  # seconds


# Kraken's error code for an expired token
_TOKEN_EXPIRED_CODE = "KT-CT-1124"


def _describe_graphql_error(error: dict[str, Any]) -> str:
    """A GraphQL error's message plus Kraken's details, when it gives any.

    Kraken puts the useful part of a rejected mutation in extensions: a bare
    "Serializer validation error." says nothing on its own, while
    validationErrors names the field and the rule it broke.
    """
    message = error.get("message") or "unknown"
    extensions = error.get("extensions") or {}
    details: list[str] = []
    for item in extensions.get("validationErrors") or []:
        if not isinstance(item, dict) or not item.get("message"):
            continue
        path = item.get("inputPath") or item.get("path")
        where = (
            ".".join(str(p) for p in path) if isinstance(path, list) and path else ""
        )
        details.append(f"{where}: {item['message']}" if where else str(item["message"]))
    description = extensions.get("errorDescription")
    if description and description != message and description not in details:
        details.insert(0, str(description))
    return f"{message} ({'; '.join(details)})" if details else message


def _is_token_expiry(error: dict[str, Any], *, strict: bool) -> bool:
    """Whether a GraphQL error says the token has expired.

    Queries retry on any "expired" message, as before: a needless retry costs
    one request. A mutation is only sent again when the error is clearly about
    the token, so an unrelated "...expired" error can't apply a change twice.
    """
    message = (
        error.get("message")
        or ""  # pragma: no mutate: a non-empty default lacks "expired"
    ).lower()
    if "expired" not in message:
        return False
    if not strict:
        return True
    code = (error.get("extensions") or {}).get("errorCode")
    return code == _TOKEN_EXPIRED_CODE or "jwt" in message or "token" in message


class RidesOutBlips:
    """For coordinators: keep the last data through a brief, known E.ON error.

    An error that says nothing about the data itself (E.ON asked too often,
    or a car switch caught part-way) would otherwise make every entity
    unavailable until the next poll, and set off automations watching them.
    Only one missed scheduled poll is ridden out: if the last good poll was
    two update intervals ago or more, the error is raised as usual.
    """

    data: dict[str, Any] | None
    _good_at: datetime | None = None

    def _note_good_poll(self) -> None:
        self._good_at = dt_util.utcnow()

    def _ride_out(
        self, err: UpdateFailed, harmless: tuple[str, ...], interval: timedelta
    ) -> dict[str, Any]:
        """The last data to keep showing for this error; re-raises it otherwise."""
        if (
            self.data is None
            or self._good_at is None
            or not any(text in str(err) for text in harmless)
            or dt_util.utcnow() - self._good_at >= 2 * interval
        ):
            raise err
        _LOGGER.debug("Keeping the last E.ON Next data through: %s", err)
        return self.data


class GraphQLError(UpdateFailed):
    """E.ON answered the request, but with errors (a rate limit among them)."""


class NotSentError(UpdateFailed):
    """Nothing was sent: requests are paused after a CDN block."""


class TokenRefreshError(UpdateFailed):
    """Getting a new token failed: a slow or failing token exchange.

    Kept apart from the query it came before (or after a 401), which may never
    have been sent: a token timeout is no reason to split a readings query.
    """


def not_applied(err: BaseException | None) -> bool:
    """Whether a failed change certainly wasn't made: refused, or never sent.

    A lost answer (a timeout, a dropped connection, a server error) isn't
    certain either way. Anything that fails getting a token is before the change.
    """
    if isinstance(
        err, (GraphQLError, TokenRefreshError, NotSentError, ConfigEntryAuthFailed)
    ):
        return True
    cause = err.__cause__ if err else None
    # No connection was made: refused, or timed out while connecting
    if isinstance(
        cause, (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)
    ):
        return True
    # E.ON or its CDN turning it away, rate limits included. Not 408, a timeout
    return (
        isinstance(cause, aiohttp.ClientResponseError)
        and 400 <= cause.status < 500
        and cause.status != 408
    )


class EonNextEVCoordinator(RidesOutBlips, DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that owns the API session and keeps tokens fresh."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        scan_minutes = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=scan_minutes),
        )
        self._entry = entry
        self._session = create_session()

        self.account_number: str = entry.data[CONF_ACCOUNT_NUMBER]
        self.device_id: str | None = entry.data.get(CONF_DEVICE_ID)
        # The car last followed. Unlike device_id it outlives an answer with no
        # car, so the entities stay on it once E.ON lists cars again
        self._followed = self.device_id

        # Entries created before the API-key switch have no key; the first
        # token fetch raises ConfigEntryAuthFailed so HA prompts for one.
        self._api_key: str | None = entry.data.get(CONF_API_KEY)
        self._token: str = entry.data.get(CONF_TOKEN, "")
        self._token_expiry: int = entry.data.get(CONF_TOKEN_EXPIRY, 0)  # Unix timestamp
        # The energy coordinators share this token, so refreshes must not race
        self._token_lock = asyncio.Lock()
        # False once E.ON's API has removed the deprecated ocppConnection field
        self._ocpp_supported = True
        # A poll that overlaps a preference write may carry the values from
        # before it, or the write itself before its read-back lands. Either way
        # it isn't news, so such a poll neither reports a change nor replaces
        # the preferences being shown. _prefs_version moves on when a write
        # starts and when fresh preferences are shown; _prefs_writing counts
        # writes still in progress.
        self._prefs_version = 0
        self._prefs_writing = 0
        # The same for the Smart Charging switch's pauses: a poll that overlaps
        # one may not show it yet, so it mustn't forget the car
        self._pause_version = 0
        self._pausing = 0
        self._pause_listeners: set[Callable[[], None]] = set()
        # Writes read E.ON's values, change one or both and send them back, so
        # two overlapping writes would each send back the other's stale value.
        # One at a time, from the fresh read to the read-back.
        self._prefs_lock = asyncio.Lock()
        # Adaptive polling (opt-in): what the last poll saw, and until when to
        # keep polling quickly after something changed
        self._adaptive: bool = entry.options.get(CONF_ADAPTIVE_POLLING, False)
        self._scan_interval = timedelta(minutes=scan_minutes)
        self._last_seen: tuple[Any, ...] | None = None
        self._busy_until: datetime | None = None
        # When the last poll started, so a plug-in sensor change never polls
        # sooner than MIN_SCAN_INTERVAL after it, and the poll it puts off
        self._last_poll_at: datetime | None = None
        self._deferred_poll: Callable[[], None] | None = None
        # plan_changed: the plan last announced (or first seen) for this car, and
        # whether a poll has just found it emptied (announced only if the next
        # poll agrees, as E.ON clears the old slots before adding new ones)
        self._announced_plan: list[dict[str, Any]] | None = None
        self._plan_emptied = False

    # ── Session and CDN-block pause ────────────────────────────────────────────

    @property
    def _blocked_until(self) -> float:
        """time.monotonic() before which polling is paused after a CDN block."""
        return self.hass.data.get(_EDGE_BLOCK_KEY, {}).get(self._entry.entry_id, 0.0)

    @_blocked_until.setter
    def _blocked_until(self, deadline: float) -> None:
        blocks = self.hass.data.setdefault(_EDGE_BLOCK_KEY, {})
        if deadline:
            blocks[self._entry.entry_id] = deadline
        else:
            blocks.pop(self._entry.entry_id, None)

    async def async_close_session(self, *_: Any) -> None:
        """Close the HTTP session; called when the entry unloads or HA stops."""
        if self._deferred_poll:
            self._deferred_poll()
            self._deferred_poll = None
        await self._session.close()

    async def _async_reset_session(self) -> None:
        """Swap in a fresh session (new connections, no cookies) after a CDN block."""
        old, self._session = self._session, create_session()
        await old.close()

    # ── Public helpers ─────────────────────────────────────────────────────────

    @property
    def device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the EV device (used by all entity platforms)."""
        ev_device = _ev_device(self.data)
        name = (
            self._kept_device_name() or ev_device.get("name") or "E.ON Next EV"
            if self._entry.data.get(CONF_NAME_DEVICE_AFTER_VEHICLE)
            else DEVICE_NAME
        )
        return DeviceInfo(
            identifiers={(DOMAIN, self.account_number)},
            name=name,
            manufacturer=ev_device.get("make") or "E.ON Next",
            model=ev_device.get("model"),
            configuration_url="https://home.eonnext.com",
        )

    @property
    def has_ev(self) -> bool:
        """True when the account has an EV (the EV entities are only created then)."""
        return bool(self.ev_device_id)

    @property
    def ev_device_id(self) -> str | None:
        """Return the Kraken device ID of the EV (from the devices query)."""
        return _ev_device(self.data).get("id")

    @property
    def shown_vehicle_id(self) -> str | None:
        """The car the EV entities show, or last showed if a poll found none."""
        return self.ev_device_id or self._followed

    # ── Cars paused from the Smart Charging switch ─────────────────────────────

    @property
    def paused_vehicles(self) -> frozenset[str]:
        """Cars the Smart Charging switch suspended and hasn't resumed.

        Kept with the entry: the entities can move to another car, or Home
        Assistant restart, between turning the switch off and back on.
        """
        return frozenset(self._entry.data.get(CONF_PAUSED_VEHICLES, ()))

    def pause_record(self, device_id: str) -> float | None:
        """What's remembered of this car's pause, to put back with set_pause.

        None if it isn't paused by the switch, 0 once E.ON has reported the
        pause, otherwise until when to wait for it to.
        """
        if device_id not in self.paused_vehicles:
            return None
        return self._entry.data.get(CONF_UNCONFIRMED_PAUSES, {}).get(device_id, 0.0)

    def set_pause(self, device_id: str, record: float | None) -> None:
        """Remember (or, with None, forget) this car's pause, kept with the entry."""
        waiting = dict(self._entry.data.get(CONF_UNCONFIRMED_PAUSES, {}))
        waiting.pop(device_id, None)
        if record:
            waiting[device_id] = record
        paused = self.paused_vehicles - {device_id}
        if record is not None:
            paused |= {device_id}
        data = {**self._entry.data, CONF_PAUSED_VEHICLES: sorted(paused)}
        data[CONF_UNCONFIRMED_PAUSES] = waiting
        self.hass.config_entries.async_update_entry(self._entry, data=data)
        for changed in list(self._pause_listeners):
            changed()

    def async_add_pause_listener(
        self, changed: Callable[[], None]
    ) -> Callable[[], None]:
        """Call changed when a pause is remembered or forgotten; returns the remover."""
        self._pause_listeners.add(changed)
        return lambda: self._pause_listeners.discard(changed)

    @contextmanager
    def pausing(self, device_id: str) -> Iterator[None]:
        """Note that the Smart Charging switch is suspending this car.

        Held while the request is out. The car stays remembered if the answer
        is lost, as E.ON may have made the change; if it certainly didn't, what
        was remembered before is put back.
        """
        before = self.pause_record(device_id)
        self.set_pause(device_id, time.time() + PAUSE_CONFIRM_SECONDS)
        self._pause_version += 1
        self._pausing += 1
        try:
            yield
        except Exception as err:
            if not_applied(err):
                self.set_pause(device_id, before)
            raise
        finally:
            self._pause_version += 1
            self._pausing -= 1

    def forget_pause(self, device_id: str) -> None:
        """This car has been resumed, or its own switch has taken it over."""
        if device_id in self.paused_vehicles:
            self.set_pause(device_id, None)

    def _forget_resumed(self, data: dict[str, Any]) -> None:
        """Forget cars E.ON no longer reports as suspended (resumed elsewhere).

        E.ON may be slow to report a new pause, so one it hasn't shown yet is
        kept for PAUSE_CONFIRM_SECONDS.
        """
        for car in data.get("devices") or []:
            car_id = car.get("id")
            if (record := self.pause_record(car_id)) is None:
                continue
            suspended = (car.get("status") or {}).get("isSuspended")
            if suspended is True and record:
                self.set_pause(car_id, 0.0)
            elif suspended is False and time.time() >= record:
                self.set_pause(car_id, None)

    async def async_vehicles_to_resume(self) -> list[str]:
        """The cars the switch paused that turning it on should resume.

        Read fresh from E.ON: cars since resumed elsewhere, or no longer on the
        account, are forgotten. An answer with no cars at all forgets nothing
        and resumes nothing. A car the switch didn't pause is never included,
        so one turned off with its own switch stays off.
        """
        listed = await self._async_read_preferences()
        cars = {
            d["id"]
            for d in listed.get("devices") or []
            if d.get("deviceType") == "ELECTRIC_VEHICLES" and d.get("id")
        }
        if not cars:
            return []
        self._forget_resumed(listed)
        for gone in self.paused_vehicles - cars:
            self.set_pause(gone, None)
        return sorted(self.paused_vehicles)

    async def async_set_preferences(
        self, departure_time: str, target_soc: int, device_id: str
    ) -> None:
        """Write the ready-by time and target SoC via setDevicePreferences.

        departure_time must be in "HH:MM" format; target_soc is a whole percentage.
        Kraken keeps one schedule per day but rejects a write whose days differ
        ("Serializer validation error"), and the E.ON Next app and E.ON's own
        updates (e.g. copying the car's charge limit) always set every day the
        same. So the new values go to all seven days. device_id is the car E.ON
        reported as linked just before the write (see _checked_vehicle), never
        the one from the last poll.
        """
        schedules = [
            {"dayOfWeek": day, "time": departure_time[:5], "max": target_soc}
            for day in (*WEEKDAYS, *WEEKEND)
        ]

        await self.async_graphql_mutation(
            MUTATION_SET_DEVICE_PREFS,
            {
                "input": {
                    "deviceId": device_id,
                    "mode": "CHARGE",
                    "unit": "PERCENTAGE",
                    "schedules": schedules,
                }
            },
        )

    async def async_set_device_preferences(
        self,
        device_id: str,
        target_soc: int | None = None,
        ready_by: str | None = None,
    ) -> dict[str, Any]:
        """Set one car's target charge and/or ready-by time, by its device ID.

        For accounts with several cars: the same as async_set_charge_preferences
        (read fresh first, read back and confirmed, preferences_changed fired),
        but written to the given car rather than the one the entities follow.
        """
        if target_soc is None and ready_by is None:
            raise HomeAssistantError("Give a target charge, a ready-by time or both")
        async with self._prefs_lock:
            return await self._async_write_preferences(
                target_soc, ready_by, True, None, device_id=device_id
            )

    async def async_set_charge_preferences(
        self,
        target_soc: int | None = None,
        ready_by: str | None = None,
        *,
        announce: bool = True,
        expected_vehicle_id: str | None = None,
    ) -> dict[str, Any]:
        """Set the target charge and/or ready-by time, and confirm E.ON kept them.

        E.ON's preferences are read fresh first, not taken from the last poll,
        which could be minutes old: E.ON always stores both values together, so
        a value that isn't given is sent back as E.ON holds it now, and the
        event reports what E.ON really held before the write. A change made
        outside Home Assistant since the last poll is reported on its own
        first. Once written, the preferences are read back: E.ON can accept a
        change and still not keep it. Raises HomeAssistantError if they don't
        match. Returns what E.ON now holds (see describe_preferences).
        """
        if target_soc is None and ready_by is None:
            raise HomeAssistantError("Give a target charge, a ready-by time or both")
        async with self._prefs_lock:
            return await self._async_write_preferences(
                target_soc, ready_by, announce, expected_vehicle_id
            )

    async def async_set_shown_preferences(
        self, target_soc: int | None = None, ready_by: str | None = None
    ) -> None:
        """async_set_charge_preferences for a control: only for the car it shows.

        E.ON may have moved to another car since the last poll. Nothing is sent
        then, and the entities are refreshed to show the car E.ON is on now.
        """
        try:
            await self.async_set_charge_preferences(
                target_soc, ready_by, expected_vehicle_id=self.shown_vehicle_id
            )
        except ServiceValidationError:
            await self.async_request_refresh()
            raise

    async def async_check_shown_vehicle(self) -> str:
        """The car the entities show, if E.ON is still on it (as above if not)."""
        shown = self.shown_vehicle_id
        try:
            return _checked_vehicle(await self._async_read_preferences(), shown)["id"]
        except ServiceValidationError:
            await self.async_request_refresh()
            raise

    async def _async_write_preferences(
        self,
        target_soc: int | None,
        ready_by: str | None,
        announce: bool,
        expected_vehicle_id: str | None,
        expected_target: int | None = None,
        *,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """async_set_charge_preferences, for a caller already holding _prefs_lock.

        With expected_target, nothing is sent unless E.ON still holds that
        target (TargetChangedError): a replan uses it so a change made in the
        E.ON Next app part-way through isn't overwritten. With device_id, the
        write goes to that car (one of several on the account) instead of the
        one the entities follow.
        """
        self._prefs_version += 1
        self._prefs_writing += 1
        try:
            now = await self._async_read_preferences()
            ev = (
                _listed_car(now, device_id)
                if device_id
                else _checked_vehicle(now, expected_vehicle_id)
            )
            for changed in self._note_outside_change(self.data, now):
                self._show_schedules(changed.get("id"), _schedules_of(changed))
            previous = _schedules_of(ev)
            current = describe_preferences(previous)
            if (
                expected_target is not None
                and current["target_charge"] != expected_target
            ):
                raise TargetChangedError(current["target_charge"])
            if target_soc is None:
                target_soc = current["target_charge"] or DEFAULT_TARGET_SOC
            if ready_by is None:
                ready_by = current["ready_by"] or DEFAULT_READY_BY
            target_soc = int(target_soc)
            ready_by = ready_by[:5]

            await self.async_set_preferences(ready_by, target_soc, ev["id"])
            # E.ON re-plans after a change: look again soon
            self._start_busy()
            return await self._async_confirm_preferences(
                ready_by,
                target_soc,
                ev["id"],
                previous,
                announce,
            )
        finally:
            self._prefs_writing -= 1

    async def async_replan(
        self, expected_vehicle_id: str | None = None
    ) -> dict[str, Any]:
        """Ask E.ON to plan the charging again.

        E.ON re-plans whenever the preferences change, so the target charge is
        moved 5% and put straight back: the same thing that works by hand in the
        E.ON Next app when its plan doesn't line up with the ready-by time. The
        net result is no change, so no preferences_changed event is fired.
        """
        # Both writes are made in one turn, so no other write can read the
        # nudged target in between and send it back as the real one
        async with self._prefs_lock:
            ev = _checked_vehicle(
                await self._async_read_preferences(), expected_vehicle_id
            )
            # Both steps go to this car, even if E.ON switches car in between
            vehicle_id = ev["id"]
            current = describe_preferences(_schedules_of(ev))
            # Nothing to re-plan: writing defaults would create settings the
            # owner never chose
            if current["target_charge"] is None or current["ready_by"] is None:
                raise HomeAssistantError(
                    "E.ON Next holds no charging preferences to re-plan"
                )
            target = current["target_charge"]
            nudge = target - 5 if target - 5 >= 10 else target + 5
            # Only the target is given: each write keeps the ready-by time E.ON holds
            try:
                await self._async_write_preferences(
                    nudge, None, False, vehicle_id, target
                )  # pragma: no mutate: None and False are both falsy
            except ServiceValidationError:
                # Refused before anything was written
                raise
            except TargetChangedError as err:
                # Changed (in the E.ON Next app, say) since it was read above:
                # nothing was sent, and that change makes E.ON plan again anyway
                raise HomeAssistantError(
                    f"E.ON Next's target charge changed from {target}% to "
                    f"{err.found} just before re-planning, so nothing was sent"
                ) from err
            except VehicleSwitchedError as err:
                # The nudge was sent, then E.ON dropped the car
                raise HomeAssistantError(
                    f"E.ON Next stopped listing the car during re-planning, so vehicle "
                    f"{vehicle_id} may have been left at {nudge}%"
                ) from err
            except HomeAssistantError as err:
                # E.ON may have taken the nudge (a failed read-back, say), and the
                # restore won't run, so say where the target may have been left
                raise HomeAssistantError(
                    f"E.ON Next may have been left at {nudge}% while re-planning: {err}"
                ) from err
            try:
                result = await self._async_write_preferences(
                    target, None, False, None, nudge, device_id=vehicle_id
                )  # pragma: no mutate: None and False are both falsy
            except TargetChangedError as err:
                # Someone set a target of their own after the nudge: keep it
                # rather than putting the old one back over it. One set to the
                # nudged value itself can't be told from the nudge (E.ON gives
                # no revision to compare), so that one is still restored
                raise HomeAssistantError(
                    f"E.ON Next's target charge was changed to {err.found} while "
                    f"re-planning, so it was kept rather than put back to {target}%"
                ) from err
            except ServiceValidationError as err:
                # E.ON dropped the car after the nudge
                raise HomeAssistantError(
                    f"E.ON Next stopped listing the car during re-planning, so vehicle "
                    f"{vehicle_id} was left at {nudge}%"
                ) from err
            except VehicleSwitchedError as err:
                # The restore was sent, then E.ON dropped the car, so whether it
                # took it is unknown
                raise HomeAssistantError(
                    f"Re-planning sent vehicle {vehicle_id} back to {target}%, but "
                    f"E.ON Next stopped listing it before that was confirmed, so its "
                    f"target is unknown"
                ) from err
            except HomeAssistantError as err:
                raise HomeAssistantError(
                    f"E.ON Next may have been left at {nudge}% while re-planning: {err}"
                ) from err
        await self.async_request_refresh()
        return result

    async def async_linked_vehicle_id(self) -> str | None:
        """The car E.ON reports as linked right now (read fresh, not polled)."""
        return _ev_device(await self._async_read_preferences()).get("id")

    async def async_planned_dispatches(
        self, device_id: str | None
    ) -> list[dict[str, Any]]:
        """E.ON's planned slots for this car as it holds them now (empty with no car)."""
        if not device_id:
            return []
        data = await self.async_graphql_query(QUERY_DISPATCHES, {"deviceId": device_id})
        return data.get("flexPlannedDispatches") or []

    def polled_plan(self, device_id: str | None) -> list[dict[str, Any]] | None:
        """E.ON's planned slots for this car as of the last poll; None if unknown.

        None when the last poll was for another car, or there hasn't been one.
        """
        data = self.data or {}
        if not device_id or _ev_device(data).get("id") != device_id:
            return None
        return data.get("flexPlannedDispatches") or []

    async def async_wait_for_new_plan(
        self,
        before: list[dict[str, Any]] | None,
        device_id: str | None,
        *,
        compared: bool = True,
    ) -> dict[str, Any]:
        """Wait until E.ON's plan for `device_id` differs from `before`.

        Checked every PLAN_CHECK_SECONDS for up to PLAN_WAIT_MINUTES; a new plan
        counts once two checks in a row agree on it. Slots that have finished
        are left out of every comparison, as E.ON drops them from its plan as
        they end. Returns the plan (see describe_plan) with changed: True, or
        the plan as it stands with changed: False if E.ON didn't change it in
        time - it may have kept the same slots.

        With compared False, `before` is only the last poll's plan (the plan
        couldn't be read just before the change): it still decides when to
        stop waiting, but it may be out of date, so changed is None. With no
        `before` at all, the plan is the first one two checks agree on.

        A check that fails is skipped; if every one fails, that's an error. So
        is the integration moving to another car while waiting: its plan can't be
        compared with this one's. The write can have gone to a car E.ON moved to
        since the last poll; the car polled then isn't a switch, and is accepted
        until a poll finds the car written to.
        """
        polled = self.device_id
        plan: list[dict[str, Any]] | None = None
        # The plan read before `plan`
        earlier: list[dict[str, Any]] | None = (
            None  # pragma: no mutate: always set before it is read
        )
        settling: list[dict[str, Any]] | None = None
        failed: UpdateFailed | None = (
            None  # pragma: no mutate: always set before it is read
        )
        for _ in range(PLAN_CHECKS):
            await asyncio.sleep(PLAN_CHECK_SECONDS)
            # The preferences are already set: one failed look shouldn't lose that
            looked: list[dict[str, Any]] | None = None
            try:
                looked = await self.async_planned_dispatches(device_id)
            except UpdateFailed as err:
                _LOGGER.debug("Couldn't check E.ON Next's plan, trying again: %s", err)
                failed = err
            # Polls carry on meanwhile and follow E.ON to the car it's linked to
            if self.device_id == device_id:
                polled = device_id
            elif self.device_id != polled:
                raise HomeAssistantError(
                    "The charging preferences were set, but E.ON Next switched "
                    "to another car while waiting for its plan"
                )
            if looked is None:
                continue
            earlier, plan = plan, looked
            now = dt_util.utcnow()
            key = _live_key(plan, now)
            # Changed, and the same on the next look: E.ON has finished re-planning
            # rather than been caught part-way (between clearing and adding slots)
            if settling is not None and key == _live_key(settling, now):
                break
            new = before is None or key != _live_key(before, now)
            settling = plan if new else None
        if plan is None:
            raise HomeAssistantError(
                f"The charging preferences were set, but E.ON Next's plan couldn't be read: {failed}"
            )
        now = dt_util.utcnow()
        changed = (
            _live_key(plan, now) != _live_key(before, now)
            if compared and before is not None
            else None
        )
        # Whether the last two plans read agree: always so when a new plan
        # ended the wait, but not when time ran out on one read only once, which
        # E.ON may still have been part-way through making
        settled = earlier is not None and _live_key(earlier, now) == _live_key(
            plan, now
        )
        return {"changed": changed, "settled": settled, **describe_plan(plan)}

    def _start_busy(self, *, always: bool = False) -> None:
        """Poll every MIN_SCAN_INTERVAL minutes for a while now.

        After a preference write (adaptive polling only), as E.ON re-plans
        after a change, and on a plug-in sensor change (always). The caller's
        refresh picks the new interval up.
        """
        if self._adaptive or always:
            self._busy_until = dt_util.utcnow() + timedelta(
                minutes=ADAPTIVE_BUSY_MINUTES
            )
            self.update_interval = min(
                self._scan_interval, timedelta(minutes=MIN_SCAN_INTERVAL)
            )

    async def async_plug_in_changed(self) -> None:
        """The plug-in sensor changed: poll now, then quickly for a while.

        E.ON takes a few minutes to see a car plugged in or unplugged, so one
        poll now isn't enough: polls every MIN_SCAN_INTERVAL minutes follow
        for ADAPTIVE_BUSY_MINUTES, adaptive polling or not. The poll is never
        sooner than MIN_SCAN_INTERVAL after the last one: it's put off till
        then if need be, and a change while one is put off adds none. So a
        sensor that changes often (a charger going from charging to paused
        and back) never polls more often than that.
        """
        now = dt_util.utcnow()
        self._start_busy(always=True)
        if self._deferred_poll:
            return
        wait = (
            timedelta(minutes=MIN_SCAN_INTERVAL) - (now - self._last_poll_at)
            if self._last_poll_at
            else timedelta(0)
        )
        if wait <= timedelta(0):
            await self.async_request_refresh()
        else:
            self._deferred_poll = async_call_later(
                self.hass, wait, self._async_deferred_poll
            )

    @callback
    def _async_deferred_poll(self, _now: datetime) -> None:
        """The poll a plug-in sensor change put off (see async_plug_in_changed)."""
        self._deferred_poll = None
        # The entry's own background task, so unloading cancels it part-way
        self._entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN}_plug_in"
        )

    def _note_poll_start(self) -> None:
        """Note when this poll started, and end quick polling that's over.

        Also drops a poll a plug-in sensor change put off, as this one stands
        in for it.

        Done here, before the poll, rather than only after a good one, so
        polls that fail (a rate limit, E.ON down) don't keep polling quickly.
        """
        now = self._last_poll_at = dt_util.utcnow()
        if self._deferred_poll:
            # This poll does what the one a plug-in sensor change put off would
            # have, and that one would now come too soon after it
            self._deferred_poll()
            self._deferred_poll = None
        if (
            self._busy_until
            and now >= self._busy_until
            and self.update_interval != self._scan_interval
        ):
            _LOGGER.debug("Next E.ON Next poll in %s", self._scan_interval)
            self.update_interval = self._scan_interval

    def _note_plan_change(
        self, old: dict[str, Any] | None, new: dict[str, Any]
    ) -> None:
        """Fire plan_changed when E.ON's planned slots for the same car have changed.

        Nothing on the first poll (nothing to compare with). When the entities
        have moved to another car, it's compared with that car's own last plan.
        Slots are compared by start, end and type, not kWh, which E.ON
        recalculates as the car's charge updates, and slots that have finished
        are left out: E.ON drops them from its plan as they end. A plan that
        is suddenly empty is only announced if the next poll finds it empty
        too, as E.ON clears the old slots before adding the new ones.
        """
        old_ev, new_ev = _ev_device(old), _ev_device(new)
        after = new.get("flexPlannedDispatches") or []
        if old and old_ev.get("id") != new_ev.get("id"):
            plans = {c.get("id"): c.get("plan") for c in old.get("ev_fleet") or []}
            self._announced_plan, self._plan_emptied = (
                plans.get(new_ev.get("id")),
                False,
            )
        before = self._announced_plan
        if before is None or not old:
            self._announced_plan, self._plan_emptied = after, False
            return
        now = dt_util.utcnow()
        live = _live(after, now)
        if _live_key(before, now) == _plan_key(live):
            # Same slots (perhaps new kWh): keep the latest for previous_*
            self._announced_plan, self._plan_emptied = after, False
            return
        if not live and not self._plan_emptied:
            self._plan_emptied = True
            return
        self._announced_plan, self._plan_emptied = after, False
        was, now_plan = describe_plan(before), describe_plan(after)
        self.hass.bus.async_fire(
            EVENT_PLAN_CHANGED,
            {
                "config_entry_id": self._entry.entry_id,
                "device_id": new_ev.get("id"),
                "vehicle": new_ev.get("name"),
                **now_plan,
                "previous_start": was["start"],
                "previous_end": was["end"],
                "previous_energy_kwh": was["energy_kwh"],
                "previous_slots": was["slots"],
            },
        )

    async def _async_read_preferences(self) -> dict[str, Any]:
        """The account's devices with their preferences, as E.ON holds them now.

        The car to follow, judged on this answer, comes first: a command sent just
        after E.ON takes on another car goes to that car, as the next poll would.
        """
        return self._followed_first(
            await self.async_graphql_query(
                QUERY_DEVICE_PREFERENCES, {"accountNumber": self.account_number}
            )
        )

    def _followed_first(self, data: dict[str, Any]) -> dict[str, Any]:
        """data with the car to follow first, which is the one _ev_device takes."""
        car = _car_to_follow(data, self._followed, self.paused_vehicles)
        if car is None:
            return data
        devices = sorted(data["devices"], key=lambda d: d.get("id") != car)
        return {**data, "devices": devices}

    async def _async_confirm_preferences(
        self,
        ready_by: str,
        target_soc: int,
        device_id: str,
        previous: list[dict[str, Any]],
        announce: bool,
    ) -> dict[str, Any]:
        """Read back what was just written; show it, announce it, or raise.

        device_id and previous are the car and preferences E.ON held just
        before the write.
        """
        expected = normalise_schedules(
            [
                {"dayOfWeek": d, "time": ready_by, "max": target_soc}
                for d in (*WEEKDAYS, *WEEKEND)
            ]
        )
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(CONFIRM_RETRY_DELAY)
            # The car written to, whichever one is followed now
            ev = _listed_car(
                await self._async_read_preferences(), device_id, written=True
            )
            schedules = _schedules_of(ev)
            if normalise_schedules(schedules) == expected:
                break

        # Whatever E.ON holds is what the entities should show, matched or not
        self._show_schedules(ev.get("id"), schedules)
        held = describe_preferences(schedules)
        if normalise_schedules(schedules) != expected:
            # E.ON took the write and then put something else in its place (its
            # own default, say). Nobody in Home Assistant chose that, and as it's
            # already shown the next poll won't see it change, so it's reported
            # now - unless E.ON simply ignored the write and nothing changed.
            if (
                announce
                and normalise_schedules(schedules)
                and normalise_schedules(schedules) != normalise_schedules(previous)
            ):
                self._fire_preferences_changed(
                    "outside_home_assistant", previous, schedules, ev
                )
            raise HomeAssistantError(
                f"E.ON Next accepted {target_soc}% by {ready_by} but still shows "
                f"{_describe_for_humans(held)}"
            )
        if announce and normalise_schedules(previous) != expected:
            self._fire_preferences_changed("home_assistant", previous, schedules, ev)
        # The car read back holding them: the one the write went to
        return {**held, "vehicle_id": device_id}

    def _show_schedules(
        self, device_id: str | None, schedules: list[dict[str, Any]]
    ) -> None:
        """Put freshly read schedules into the data the entities read."""
        if not self.data:
            return
        devices = self.data.get("devices") or []
        if not any(d.get("id") == device_id for d in devices):
            return
        self._prefs_version += 1
        updated = [
            {
                **d,
                "preferences": {**(d.get("preferences") or {}), "schedules": schedules},
            }
            if d.get("id") == device_id
            else d
            for d in devices
        ]
        self.async_set_updated_data(
            _with_legacy_keys({**self.data, "devices": updated})
        )

    def _note_outside_change(
        self, old: dict[str, Any] | None, new: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Fire preferences_changed for each car whose values E.ON has changed.

        Cars are matched by device ID, so every car on the account is covered
        wherever E.ON lists it. Returns the cars reported. Nothing is reported
        for a car there was nothing to compare with (the first poll, or a car
        new to the account), or one E.ON shows no preferences for.
        """
        shown = {d["id"]: d for d in fleet_cars(old)}
        changed = []
        for new_ev in fleet_cars(new):
            if new_ev["id"] not in shown:
                continue
            before = _schedules_of(shown[new_ev["id"]])
            after = _schedules_of(new_ev)
            normalised = normalise_schedules(after)
            if not normalised or normalised == normalise_schedules(before):
                continue
            _LOGGER.info(
                "E.ON Next's charging preferences were changed outside Home Assistant: %s -> %s",
                _describe_for_humans(describe_preferences(before)),
                _describe_for_humans(describe_preferences(after)),
            )
            self._fire_preferences_changed(
                "outside_home_assistant", before, after, new_ev
            )
            changed.append(new_ev)
        return changed

    def _keep_shown_preferences(self, data: dict[str, Any]) -> dict[str, Any]:
        """data with each car's preferences as currently shown.

        Every car already shown keeps what's shown, wherever E.ON lists it: a
        write to any car can overlap the poll. A car the poll finds for the
        first time shows what E.ON holds.
        """
        shown = {
            d["id"]: d.get("preferences")
            for d in ((self.data or {}).get("devices") or [])
            if d.get("deviceType") == "ELECTRIC_VEHICLES" and d.get("id")
        }
        devices = data.get("devices") or []
        if not any(d.get("id") in shown for d in devices):
            return data
        return {
            **data,
            "devices": [
                {**d, "preferences": shown[d["id"]]} if d.get("id") in shown else d
                for d in devices
            ],
        }

    def _fire_preferences_changed(
        self,
        changed_by: str,
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
        ev: dict[str, Any],
    ) -> None:
        was, now = describe_preferences(before), describe_preferences(after)
        self.hass.bus.async_fire(
            EVENT_PREFERENCES_CHANGED,
            {
                "config_entry_id": self._entry.entry_id,
                "device_id": ev.get("id"),
                "vehicle": ev.get("name"),
                "changed_by": changed_by,
                "target_charge": now["target_charge"],
                "ready_by": now["ready_by"],
                "same_every_day": now["same_every_day"],
                "previous_target_charge": was["target_charge"],
                "previous_ready_by": was["ready_by"],
            },
        )

    async def async_graphql_mutation(
        self, mutation: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute a GraphQL mutation and return the response data.

        Takes the same path as queries, so a change made from Home Assistant
        gets the same handling as a poll: the token is refreshed and the request
        sent again once if Kraken rejects it (a rejected token means nothing
        ran, so the change can't be applied twice), the CDN-block pause is
        respected, and connection and HTTP failures are raised as UpdateFailed,
        a HomeAssistantError, so the UI shows what went wrong.
        """
        return await self._async_graphql(mutation, variables, mutation=True)

    # ── DataUpdateCoordinator hook ─────────────────────────────────────────────

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch a fresh snapshot, keeping the last one through a rate limit."""
        self._note_poll_start()
        try:
            data = await self._async_fetch()
        except UpdateFailed as err:
            return self._ride_out(err, (RATE_LIMIT_ERROR,), self._scan_interval)
        self._note_good_poll()
        return data

    async def _async_fetch(self) -> dict[str, Any]:
        """Fetch a fresh snapshot from the Kraken GraphQL API.

        With the EV's device ID known, one request fetches the devices and the
        planned dispatches. When the car followed changes (E.ON smart-charges one
        car at a time, see _car_to_follow) that request either
        fails or returns the old car's dispatches, so the devices are fetched on
        their own and the dispatches again for the new ID.
        """
        prefs_version = self._prefs_version
        pause_version = self._pause_version
        variables = {"accountNumber": self.account_number}
        data: dict[str, Any] | None = None
        if self.device_id:
            try:
                data = await self._async_query_ev(
                    True, {**variables, "deviceId": self.device_id}
                )
            except UpdateFailed as err:
                # A GraphQL error here is usually the stored device ID no longer
                # being on the account; anything else (connection, CDN) is re-raised
                if not str(err).startswith("GraphQL errors"):
                    raise
                _LOGGER.debug("Combined EV query failed (%s); refetching devices", err)
        if data is None:
            try:
                data = await self._async_query_ev(False, variables)
            except UpdateFailed as err:
                # Accounts without an EV or smart charger (energy-only customers)
                # make Kraken answer this way. That is a normal state, not a failure.
                if NO_DEVICE_ERROR not in str(err):
                    raise
                _LOGGER.debug("No EV device on the account (%s)", err)
                data = {"devices": []}
                # A stored ID that has gone must not be used for writes. If a car
                # is linked again, the next poll finds it and stores its ID.
                self.device_id = None

        # Before choosing the car to follow, which stays on a paused one
        if not self._pausing and pause_version == self._pause_version:
            self._forget_resumed(data)
        data = self._followed_first(data)
        ev_id = _ev_device(data).get("id")
        if not ev_id:
            data = {**data, "flexPlannedDispatches": []}
        elif ev_id != self.device_id or "flexPlannedDispatches" not in data:
            # New or changed car, or the combined query failed and the fallback
            # had no dispatches. Without this the slots would read as empty for
            # a poll and smart_charging_scheduled would flicker off.
            data = {
                **data,
                **await self.async_graphql_query(QUERY_DISPATCHES, {"deviceId": ev_id}),
            }

        # Each car's own plan (several cars on one account)
        data = {**data, "ev_fleet": await self._async_fleet(data, ev_id)}
        # Only once everything is read: a poll that fails moves nothing
        if ev_id and ev_id != self.device_id:
            self._remember_device_id(ev_id)

        self._sync_device_info(_ev_device(data))
        self._update_vehicle_link_issue(data)
        if self._prefs_writing or self._prefs_version != prefs_version:
            # A write overlapped this poll: what's shown is at least as new
            data = self._keep_shown_preferences(data)
        else:
            self._note_outside_change(self.data, data)
        self._note_plan_change(self.data, data)
        self._adapt_interval(data)
        return _with_legacy_keys(data)

    async def _async_fleet(
        self, data: dict[str, Any], ev_id: str | None
    ) -> list[dict[str, Any]]:
        """Each EV's own planned dispatches, as [{"id", "plan"}].

        Only the plan is kept here; everything else about a car (preferences
        included) is read from data["devices"], so there is one copy of it.
        Only reads: the car already followed reuses its dispatches, each other
        car gets one flexPlannedDispatches query unless E.ON can't reach it
        (away or unplugged), when it has no plan and isn't asked. A failed read
        keeps that car's last plan, or None if it has never been read.
        """
        previous = {
            car.get("id"): car for car in ((self.data or {}).get("ev_fleet") or [])
        }
        fleet: list[dict[str, Any]] = []
        for device in data.get("devices") or []:
            car_id = device.get("id")
            if device.get("deviceType") != "ELECTRIC_VEHICLES" or not car_id:
                continue
            if car_id == ev_id:
                plan = data.get("flexPlannedDispatches") or []
            elif (device.get("status") or {}).get(
                "currentState"
            ) == SMART_CONTROL_NOT_AVAILABLE:
                plan = []
            else:
                try:
                    plan = (
                        await self.async_graphql_query(
                            QUERY_DISPATCHES, {"deviceId": car_id}
                        )
                    ).get("flexPlannedDispatches") or []
                except UpdateFailed as err:
                    _LOGGER.debug(
                        "Plan for another car not read (%s); keeping last", err
                    )
                    plan = (previous.get(car_id) or {}).get("plan")
            fleet.append({"id": car_id, "plan": plan})
        return fleet

    def _adapt_interval(self, data: dict[str, Any]) -> None:
        """Choose when to poll next.

        - With adaptive polling, for ADAPTIVE_BUSY_MINUTES after the car's
          smart-control state, E.ON's plan or the car itself changes (plugged
          in, unplugged, a new plan): every MIN_SCAN_INTERVAL minutes, so a new
          plan or a problem shows quickly. The same after a preference write or
          a plug-in sensor change (see _start_busy), the latter with or without
          adaptive polling.
        - Otherwise the scan interval. Never slower: the burst only starts once
          a poll sees the change, so polling less often while idle would delay
          a newly plugged-in car's plan.
        """
        now = dt_util.utcnow()
        if self._adaptive:
            ev = _ev_device(data)
            state = (ev.get("status") or {}).get("currentState")
            plan = tuple(
                (d.get("start"), d.get("end"))
                for d in data.get("flexPlannedDispatches") or []
            )
            seen = (ev.get("id"), state, plan)
            if self._last_seen is not None and seen != self._last_seen:
                self._busy_until = now + timedelta(minutes=ADAPTIVE_BUSY_MINUTES)
            self._last_seen = seen

        base = self._scan_interval
        if self._busy_until and now < self._busy_until:
            interval = min(base, timedelta(minutes=MIN_SCAN_INTERVAL))
        else:
            interval = base
        if interval != self.update_interval:
            _LOGGER.debug("Next E.ON Next poll in %s", interval)
            self.update_interval = interval

    async def _async_query_ev(
        self, with_dispatches: bool, variables: dict[str, Any]
    ) -> dict[str, Any]:
        """Run the EV query, dropping ocppConnection for good once E.ON removes it."""
        if self._ocpp_supported:
            query = QUERY_EV_DATA_WITH_DISPATCHES if with_dispatches else QUERY_EV_DATA
            try:
                return await self.async_graphql_query(query, variables)
            except UpdateFailed as err:
                if "ocppConnection" not in str(err):
                    raise
                self._ocpp_supported = False
                _LOGGER.warning(
                    "E.ON Next no longer answers ocppConnection (%s); "
                    "Charger Online will stay unknown",
                    err,
                )
        query = (
            QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP
            if with_dispatches
            else QUERY_EV_DATA_NO_OCPP
        )
        return await self.async_graphql_query(query, variables)

    def _registry_device(self) -> dr.DeviceEntry | None:
        """The account's EV device as registered, or None before it's added."""
        # Looked up through the entry's own devices: async_get_device by
        # identifiers is deprecated, and its replacements need a newer HA
        # than this integration supports
        identifier = (DOMAIN, self.account_number)
        return next(
            (
                d
                for d in dr.async_entries_for_config_entry(
                    dr.async_get(self.hass), self._entry.entry_id
                )
                if identifier in d.identifiers
            ),
            None,
        )

    def _kept_device_name(self) -> str | None:
        """The name the device already has, while a car on the account has it.

        For entries whose device is named after the car: a restart mustn't
        rename it after whichever car is followed then.
        """
        device = self._registry_device()
        names = {car.get("name") for car in fleet_cars(self.data)}
        return device.name if device and device.name in names else None

    def _sync_device_info(self, ev: dict[str, Any]) -> None:
        """Keep the device's make and model in step with the car E.ON is linked to.

        Entities only pass DeviceInfo when they are first added, so without this
        the device would keep showing the previous car after a switch until
        Home Assistant restarts. The name is left alone: entity names hang off it.
        """
        if not ev:
            return
        device = self._registry_device()
        if device is None:
            return
        manufacturer = ev.get("make") or "E.ON Next"
        model = ev.get("model")
        if (device.manufacturer, device.model) != (manufacturer, model):
            dr.async_get(self.hass).async_update_device(
                device.id, manufacturer=manufacturer, model=model
            )

    def _update_vehicle_link_issue(self, data: dict[str, Any]) -> None:
        """Raise a repair when E.ON reports a problem with its link to a car.

        Cleared again as soon as the alerts and the broken state are gone.
        """
        # Every car's, each with its own repair: the entities can move on from
        # the one with the problem, and ignoring one must not hide another's
        raised = set()
        cars = [
            d
            for d in data.get("devices") or []
            if d.get("deviceType") == "ELECTRIC_VEHICLES"
        ]
        # Ignoring the single repair earlier versions raised carries over only
        # on a one-car account: it doesn't keep which car it was for across a
        # restart, and another car's problem mustn't start out ignored
        ignored = len(cars) == 1 and was_ignored(
            self.hass, f"{ISSUE_VEHICLE_LINK}_{self._entry.entry_id}"
        )
        for car in cars:
            if not (problem := vehicle_link_problem(car)):
                continue
            issue_id = vehicle_link_issue_id(self._entry.entry_id, car.get("id"))
            raised.add(issue_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_VEHICLE_LINK,
                translation_placeholders={
                    "vehicle": car.get("name") or "your vehicle",
                    "details": problem,
                },
            )
            if ignored:
                ir.async_ignore_issue(self.hass, DOMAIN, issue_id, True)
        delete_vehicle_link_issues(self.hass, self._entry.entry_id, keep=raised)

    def _remember_device_id(self, device_id: str) -> None:
        """Store the EV's device ID (first sight, or a different car was linked)."""
        self.device_id = self._followed = device_id
        self.hass.config_entries.async_update_entry(
            self._entry,
            data={**self._entry.data, CONF_DEVICE_ID: device_id},
        )

    # ── Token management ───────────────────────────────────────────────────────

    async def _ensure_valid_token(self) -> None:
        """Proactively fetch a new access token if it expires within 5 minutes."""
        async with self._token_lock:
            if time.time() >= self._token_expiry - 300:
                await self._do_token_refresh()

    async def _do_token_refresh(self) -> None:
        """Exchange the stored API key for a new Kraken token."""
        if not self._api_key:
            raise ConfigEntryAuthFailed(
                "E.ON Next no longer supports email/password sign-in. "
                "Re-authenticate with your account API key."
            )

        try:
            token, expiry = await async_obtain_token(self._session, self._api_key)
        except InvalidAuthError as err:
            raise ConfigEntryAuthFailed(
                f"E.ON Next rejected the API key: {err}"
            ) from err
        except aiohttp.ClientConnectionError as err:
            raise TokenRefreshError(
                f"Token refresh failed — connection error: {err}"
            ) from err
        except TimeoutError as err:
            raise TokenRefreshError("Timed out getting a new E.ON Next token") from err
        except aiohttp.ClientResponseError as err:
            if is_edge_block(err.status, err.headers or {}):
                # The CDN: _async_graphql pauses requests for a while
                raise
            raise TokenRefreshError(
                f"Token refresh failed — E.ON Next API error {err.status}: "
                f"{err.message}"
            ) from err
        except aiohttp.ClientError as err:
            raise TokenRefreshError(f"Token refresh failed: {err}") from err

        self._token = token
        self._token_expiry = expiry

        # Persist the new token so it survives an HA restart
        self.hass.config_entries.async_update_entry(
            self._entry,
            data={
                **self._entry.data,
                CONF_TOKEN: self._token,
                CONF_TOKEN_EXPIRY: self._token_expiry,
            },
        )
        _LOGGER.debug("E.ON Next access token refreshed successfully")

    # ── GraphQL ────────────────────────────────────────────────────────────────

    async def async_graphql_query(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a GraphQL query with a valid token and return the data dict.

        Shared by the EV and energy coordinators. Raises UpdateFailed on API or
        connection errors and ConfigEntryAuthFailed if the API key is rejected.
        """
        return await self._async_graphql(
            query, variables or {}, mutation=False
        )  # pragma: no mutate: None is falsy like False

    async def _async_graphql(
        self, query: str, variables: dict[str, Any], *, mutation: bool
    ) -> dict[str, Any]:
        """Send a query or mutation, handling tokens, CDN blocks and errors."""
        remaining = self._blocked_until - time.monotonic()
        if remaining > 0:
            raise NotSentError(
                "E.ON Next's CDN is blocking requests; not trying again for "
                f"{int(remaining // 60) + 1} min"  # pragma: no mutate: int(x / 60) == int(x // 60) for x > 0
            )

        try:
            await self._ensure_valid_token()
            data = await self._graphql_query(
                query,
                variables,
                mutation,
                retried=False,  # pragma: no mutate: None is falsy like False
            )
        except ConfigEntryAuthFailed:
            raise
        except aiohttp.ClientConnectionError as err:
            raise UpdateFailed(f"Cannot connect to E.ON Next: {err}") from err
        except TimeoutError as err:
            raise UpdateFailed("Timed out waiting for E.ON Next") from err
        except aiohttp.ClientResponseError as err:
            if is_edge_block(err.status, err.headers or {}):
                # Retries on fresh connections already failed in async_post
                self._blocked_until = time.monotonic() + EDGE_BLOCK_BACKOFF
                # Whatever the CDN has against this session, the next attempt
                # (after the pause) must not inherit it
                await self._async_reset_session()
                _LOGGER.warning(
                    "E.ON Next's CDN is still blocking requests after retrying; "
                    "pausing for %s min",
                    EDGE_BLOCK_BACKOFF // 60,
                )
            raise UpdateFailed(
                f"E.ON Next API error {err.status}: {err.message}"
            ) from err
        except aiohttp.ClientError as err:
            # Anything else on the wire, e.g. the connection dropping part-way
            # through E.ON's answer: a failed request like any other, so the
            # retries and ride-outs apply rather than an unexpected error
            raise UpdateFailed(f"Lost the connection to E.ON Next: {err}") from err

        self._blocked_until = 0.0  # pragma: no mutate: the setter treats None like 0.0
        return data

    async def _graphql_query(
        self, query: str, variables: dict[str, Any], mutation: bool, retried: bool
    ) -> dict[str, Any]:
        """POST a query or mutation, refreshing the token once if Kraken rejects it."""
        payload = {"query": query, "variables": variables}
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

        async with async_post(self._session, json=payload, headers=headers) as response:
            if response.status == 401 and not retried:
                # Token rejected mid-session — refresh once and retry
                _LOGGER.debug("Got 401 from GraphQL; refreshing token and retrying")
                async with self._token_lock:
                    await self._do_token_refresh()
                return await self._graphql_query(
                    query, variables, mutation, retried=True
                )
            await async_check_response(
                response, "GraphQL mutation" if mutation else "GraphQL query"
            )
            result = await response.json()

        if "errors" in result:
            # Check specifically for JWT expiry errors and retry once
            if not retried and any(
                _is_token_expiry(error, strict=mutation) for error in result["errors"]
            ):
                _LOGGER.debug("JWT expired in GraphQL error; refreshing and retrying")
                async with self._token_lock:
                    await self._do_token_refresh()
                return await self._graphql_query(
                    query, variables, mutation, retried=True
                )
            msgs = [_describe_graphql_error(e) for e in result["errors"]]
            prefix = "GraphQL mutation failed" if mutation else "GraphQL errors"
            raise GraphQLError(f"{prefix}: {'; '.join(msgs)}")

        return result.get("data", {})


# ── Response shaping ────────────────────────────────────────────────────────


def _ev_device(data: dict[str, Any] | None) -> dict[str, Any]:
    """The first ELECTRIC_VEHICLES entry in data["devices"], or {}."""
    return next(
        (
            d
            for d in ((data or {}).get("devices") or [])
            if d.get("deviceType") == "ELECTRIC_VEHICLES"
        ),
        {},
    )


def _car_to_follow(
    data: dict[str, Any], shown: str | None, paused: Collection[str] = ()
) -> str | None:
    """The car the EV entities follow: normally the one E.ON is smart charging.

    That's the one car whose charging E.ON is managing now. With none, and the
    car shown away, unplugged or suspended, it's the one car that's plugged in
    and ready: E.ON may never plan for it, and that's when its state matters. A
    suspended car isn't left if the Smart Charging switch paused it (in paused),
    so the switch stays on it, or if E.ON reports a problem with its link, so the
    Vehicle Link Problem sensor doesn't clear while it's still broken. Otherwise it
    stays on the car shown, so the entities don't jump when a car is unplugged.
    Until one is shown, that's E.ON's first. A car without an ID can't be followed.
    """
    cars = {
        d["id"]: d
        for d in data.get("devices") or []
        if d.get("deviceType") == "ELECTRIC_VEHICLES" and d.get("id")
    }
    states = {i: (d.get("status") or {}).get("currentState") for i, d in cars.items()}
    if shown not in states:
        shown = next(iter(states), None)
    managed = [i for i, s in states.items() if s in SMART_CONTROL_MANAGED_STATES]
    if len(managed) == 1:
        return managed[0]
    state = states.get(shown)
    absent = state == SMART_CONTROL_NOT_AVAILABLE or (
        state == SMART_CONTROL_OFF
        and shown not in paused
        and not vehicle_link_problem(cars[shown])
    )
    if not managed and absent:
        ready = [i for i, s in states.items() if s == SMART_CONTROL_CAPABLE]
        if len(ready) == 1:
            return ready[0]
    return shown


class VehicleSwitchedError(HomeAssistantError):
    """Preferences were sent, but E.ON then no longer listed the car."""


class TargetChangedError(HomeAssistantError):
    """The target charge wasn't what a replan step expected, so nothing was sent."""

    def __init__(self, found: int | None) -> None:
        """Record the target E.ON holds now (None if it holds none)."""
        self.found = "none" if found is None else f"{found}%"
        super().__init__(f"E.ON Next's target charge is now {self.found}")


def _checked_vehicle(data: dict[str, Any], expected: str | None) -> dict[str, Any]:
    """The linked vehicle in freshly read data, checked against a write's target.

    Without `expected` it's simply the linked vehicle, which must exist: a
    write never falls back to the car from the last poll. Another car (or none)
    is the caller's mistake and nothing has changed (ServiceValidationError).
    """
    ev = _ev_device(data)
    if ev.get("id") and expected in (None, ev["id"]):
        return ev
    found = ev.get("name") or ev.get("id")
    if expected is None or not ev.get("id"):
        raise ServiceValidationError(
            "E.ON Next has no car linked, so there's nothing to set; nothing was "
            "changed"
        )
    wanted = (_device_by_id(data, expected) or {}).get("name")
    if wanted in (None, found):
        wanted = f"vehicle {expected}"
    raise ServiceValidationError(
        f"The integration now follows {found}, not {wanted}; nothing was changed"
    )


def _reading(value: Any) -> float | None:
    """A Kraken DecimalReading's value ("65.00") as a number."""
    try:
        return float((value or {}).get("value"))
    except (TypeError, ValueError):
        return None


def fleet_cars(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every EV on the account, each with its own planned dispatches as "plan"."""
    plans = {
        c.get("id"): c.get("plan") or [] for c in (data or {}).get("ev_fleet") or []
    }
    return [
        {**d, "plan": plans.get(d["id"], [])}
        for d in (data or {}).get("devices") or []
        if d.get("deviceType") == "ELECTRIC_VEHICLES" and d.get("id")
    ]


def _listed_car(
    data: dict[str, Any], device_id: str, *, written: bool = False
) -> dict[str, Any]:
    """The car with this ID in freshly read data; raises if E.ON no longer lists it."""
    car = _device_by_id(data, device_id)
    if car is not None:
        return car
    if written:
        raise VehicleSwitchedError(
            "The charging preferences were sent, but E.ON Next no longer lists "
            "this car, so they couldn't be confirmed"
        )
    raise ServiceValidationError(
        "E.ON Next no longer lists this car; nothing was changed"
    )


def _device_by_id(data: dict[str, Any], device_id: str) -> dict[str, Any] | None:
    """The device with this ID from a devices(accountNumber) answer, or None."""
    return next(
        (d for d in data.get("devices") or [] if d.get("id") == device_id), None
    )


def _schedules_of(ev: dict[str, Any]) -> list[dict[str, Any]]:
    """A device's charging schedules, or []."""
    return ((ev or {}).get("preferences") or {}).get("schedules") or []


_DAY_ORDER = {day: i for i, day in enumerate((*WEEKDAYS, *WEEKEND))}


def normalise_schedules(
    schedules: list[dict[str, Any]] | None,
) -> tuple[tuple[str, str | None, int | None], ...]:
    """Schedules as comparable (day, "HH:MM", whole %) rows, Monday first.

    E.ON answers "04:00:00" and 100.0 for a write of "04:00" and 100, so both
    sides are reduced to the same form before they're compared.
    """
    rows = [
        (s["dayOfWeek"], (s.get("time") or "")[:5] or None, _soc(s.get("max")))
        for s in (schedules or [])
        if s and s.get("dayOfWeek") in _DAY_ORDER
    ]
    return tuple(sorted(rows, key=lambda row: _DAY_ORDER[row[0]]))


def describe_preferences(schedules: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The target charge and ready-by time E.ON holds, as the entities show them.

    Like the entities, the values come from the first day of the week E.ON
    lists (Monday). same_every_day is False if any day differs (only possible
    if something other than this integration set them).
    """
    rows = normalise_schedules(schedules)
    first = rows[0] if rows else (None, None, None)
    return {
        "target_charge": first[2],
        "ready_by": first[1],
        "same_every_day": len(rows) == 7 and len({row[1:] for row in rows}) == 1,
    }


def _describe_for_humans(prefs: dict[str, Any]) -> str:
    """'80% by 08:00' (with a note if the days differ)."""
    target, ready_by = prefs["target_charge"], prefs["ready_by"]
    if target is None and ready_by is None:
        return "no charging preferences"
    charge = "an unknown charge" if target is None else f"{target}%"
    text = f"{charge} by {ready_by or 'an unknown time'}"
    return text if prefs["same_every_day"] else f"{text} (not the same every day)"


def _soc(value: Any) -> int | None:
    """A Decimal percentage from Kraken ("100.00") as a whole number."""
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return None


def _plan_key(dispatches: list[dict[str, Any]]) -> tuple[tuple[Any, Any, Any], ...]:
    """What makes a plan different: each slot's start, end and type."""
    return tuple((d.get("start"), d.get("end"), d.get("type")) for d in dispatches)


def _live(dispatches: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """The slots that haven't finished by `now`.

    E.ON drops a slot from its plan once it ends, which isn't a new plan. A
    slot whose end can't be read is kept: there's no telling it has finished.
    """
    live = []
    for dispatch in dispatches:
        end = dt_util.parse_datetime(
            dispatch.get("end")
            or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        )
        if end is None or end.tzinfo is None or end > now:
            live.append(dispatch)
    return live


def _live_key(
    dispatches: list[dict[str, Any]], now: datetime
) -> tuple[tuple[Any, Any, Any], ...]:
    """The plan's key (see _plan_key) leaving out slots finished by `now`."""
    return _plan_key(_live(dispatches, now))


def describe_plan(dispatches: list[dict[str, Any]]) -> dict[str, Any]:
    """A plan as an action response or event: its first start, last end and kWh.

    energy_kwh is the total E.ON expects to add, as a positive number (E.ON
    reports it negative); None if any slot doesn't say. Times are as E.ON
    sends them (ISO 8601). Start and end are None with nothing planned.
    """
    slots = [
        {
            "start": d.get("start"),
            "end": d.get("end"),
            "energy_kwh": _kwh(d.get("energyAddedKwh")),
            "source": _dispatch_source(d.get("type")),
        }
        for d in dispatches
    ]
    energy = [s["energy_kwh"] for s in slots]
    return {
        "start": slots[0]["start"] if slots else None,
        "end": slots[-1]["end"] if slots else None,
        # Each slot is already rounded to 2 places; this only drops float noise
        "energy_kwh": None
        if None in energy
        else round(sum(energy), 2),  # pragma: no mutate
        "slots": slots,
    }


def _dispatch_source(kind: str | None) -> str | None:
    """A slot's type as the old plannedDispatches named it ("smart-charge")."""
    return DISPATCH_TYPE_SOURCES.get(kind, (kind or "").lower() or None)


def _kwh(value: Any) -> float | None:
    """A slot's energy as positive kWh, or None if missing or not numeric."""
    try:
        return round(abs(float(value)), 2)
    except (TypeError, ValueError):
        return None


def _with_legacy_keys(data: dict[str, Any]) -> dict[str, Any]:
    """Add the shapes the deprecated queries returned, built from the new ones.

    The entities read "registeredKrakenflexDevice", "vehicleChargingPreferences"
    and "plannedDispatches". Building those here from `devices` and
    `flexPlannedDispatches` keeps every entity's state and attributes exactly as
    they were, so nothing changes for users or their automations.
    """
    ev = _ev_device(data)
    status = ev.get("status") or {}
    flex = None
    if ev:
        flex = {
            "krakenflexDeviceId": ev.get("id"),
            "vehicleBatterySizeInKwh": ev.get("vehicleBatterySize"),
            "chargePointPowerInKw": ev.get("chargePointPowerOutput"),
            # plannedDispatches-era status was "Live"; devices reports "LIVE"
            "status": (status.get("current") or "").title() or None,
        }

    by_day = {
        s.get("dayOfWeek"): s
        for s in ((ev.get("preferences") or {}).get("schedules") or [])
        if s.get("dayOfWeek")
    }
    weekday = next((by_day[d] for d in WEEKDAYS if d in by_day), None)
    weekend = next((by_day[d] for d in WEEKEND if d in by_day), None)
    prefs = None
    if weekday or weekend:
        prefs = {
            "weekdayTargetTime": ((weekday or {}).get("time") or "")[:5] or None,
            "weekdayTargetSoc": _soc((weekday or {}).get("max")),
            "weekendTargetTime": ((weekend or {}).get("time") or "")[:5] or None,
            "weekendTargetSoc": _soc((weekend or {}).get("max")),
        }

    dispatches = [
        {
            "start": d.get("start"),
            "end": d.get("end"),
            "delta": d.get("energyAddedKwh"),
            "meta": {
                "source": _dispatch_source(d.get("type")),
                "location": None,
            },
        }
        for d in (data.get("flexPlannedDispatches") or [])
    ]

    return {
        **data,
        "registeredKrakenflexDevice": flex,
        "vehicleChargingPreferences": prefs,
        "plannedDispatches": dispatches,
    }


def was_ignored(hass: HomeAssistant, issue_id: str) -> bool:
    """Whether the user has ignored this repair."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    return issue is not None and issue.dismissed_version is not None


def delete_vehicle_link_issues(
    hass: HomeAssistant, entry_id: str, *, keep: Collection[str] = ()
) -> None:
    """Delete this entry's link repairs, other than those in keep."""
    # Also matches the one-per-entry ID earlier versions used
    prefix = f"{ISSUE_VEHICLE_LINK}_{entry_id}"
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in keep:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def vehicle_link_issue_id(entry_id: str, device_id: str | None) -> str:
    """The repair issue raised for this entry when E.ON loses the car."""
    # Diagnostics downloads list issue IDs, so E.ON's ID for the car is hashed
    car = hashlib.sha256(str(device_id).encode()).hexdigest()[:12]
    return f"{ISSUE_VEHICLE_LINK}_{entry_id}_{car}"


def vehicle_link_problem(ev: dict[str, Any]) -> str | None:
    """Describe what is wrong with E.ON's link to the vehicle, or None if nothing.

    Uses E.ON's own alert messages (latest first) and the device states that mean
    E.ON can't control the car until it is reconnected in the E.ON Next app.
    """
    if not ev:
        return None
    messages = [
        a.get("message") for a in (ev.get("alerts") or []) if a and a.get("message")
    ]
    state = (
        (ev.get("status") or {}).get("currentState") or ""
    ).upper()  # pragma: no mutate: any non-empty default is not a broken state
    if state in VEHICLE_LINK_BROKEN_STATES:
        reason = (
            "E.ON has lost the connection to the vehicle"
            if state == "LOST_CONNECTION"
            else ("E.ON's authorisation with the car maker failed")
        )
        messages.append(f"{reason} ({state.lower()})")
    return "; ".join(messages) or None
