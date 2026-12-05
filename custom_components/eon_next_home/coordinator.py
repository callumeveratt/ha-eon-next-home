"""DataUpdateCoordinator for E.ON Next EV Smart Charging."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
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
    ADAPTIVE_IDLE_FACTOR,
    ADAPTIVE_IDLE_MAX,
    CONF_ADAPTIVE_POLLING,
    CONF_ACCOUNT_NUMBER,
    CONF_DEVICE_ID,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    DEFAULT_SCAN_INTERVAL,
    DISPATCH_TYPE_SOURCES,
    DOMAIN,
    ISSUE_VEHICLE_LINK,
    MIN_SCAN_INTERVAL,
    MUTATION_SET_DEVICE_PREFS,
    QUERY_DISPATCHES,
    QUERY_EV_DATA,
    QUERY_EV_DATA_NO_OCPP,
    QUERY_EV_DATA_WITH_DISPATCHES,
    QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP,
    SMART_CONTROL_READY_STATES,
    VEHICLE_LINK_BROKEN_STATES,
    WEEKDAYS,
    WEEKEND,
)

_LOGGER = logging.getLogger(__name__)

# After the CDN keeps refusing requests, stop polling for this long so a block
# can lapse instead of being fed
EDGE_BLOCK_BACKOFF = 3600  # seconds

# hass.data key holding {entry_id: time.monotonic() deadline}. The pause lives
# here, not on the coordinator, because a failed setup is retried with a new
# coordinator and would otherwise forget it and hit the CDN again at once.
_EDGE_BLOCK_KEY = f"{DOMAIN}_edge_block_until"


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
        where = ".".join(str(p) for p in path) if isinstance(path, list) and path else ""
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
    message = (error.get("message") or "").lower()  # pragma: no mutate: any non-empty default lacks "expired"
    if "expired" not in message:
        return False
    if not strict:
        return True
    code = (error.get("extensions") or {}).get("errorCode")
    return code == _TOKEN_EXPIRED_CODE or "jwt" in message or "token" in message


class EonNextEVCoordinator(DataUpdateCoordinator[dict[str, Any]]):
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

        # Entries created before the API-key switch have no key; the first
        # token fetch raises ConfigEntryAuthFailed so HA prompts for one.
        self._api_key: str | None = entry.data.get(CONF_API_KEY)
        self._token: str = entry.data.get(CONF_TOKEN, "")
        self._token_expiry: int = entry.data.get(CONF_TOKEN_EXPIRY, 0)  # Unix timestamp
        # The energy coordinators share this token, so refreshes must not race
        self._token_lock = asyncio.Lock()
        # False once E.ON's API has removed the deprecated ocppConnection field
        self._ocpp_supported = True
        # Adaptive polling (opt-in): what the last poll saw, and until when to
        # keep polling quickly after something changed
        self._adaptive: bool = entry.options.get(CONF_ADAPTIVE_POLLING, False)
        self._scan_interval = timedelta(minutes=scan_minutes)
        self._last_seen: tuple[Any, ...] | None = None
        self._busy_until: datetime | None = None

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
        return DeviceInfo(
            identifiers={(DOMAIN, self.account_number)},
            name=ev_device.get("name", "E.ON Next EV"),
            manufacturer=ev_device.get("make") or "E.ON Next",
            model=ev_device.get("model"),
            configuration_url="https://home.eonnext.com",
        )

    @property
    def ev_device_id(self) -> str | None:
        """Return the Kraken device ID of the EV (from the devices query)."""
        return _ev_device(self.data).get("id")

    async def async_set_preferences(
        self,
        departure_time: str,
        target_soc: int,
    ) -> None:
        """Write the ready-by time and target SoC via setDevicePreferences.

        departure_time must be in "HH:MM" format; target_soc is a whole percentage.
        Kraken keeps one schedule per day but rejects a write whose days differ
        ("Serializer validation error"), and the E.ON Next app and E.ON's own
        updates (e.g. copying the car's charge limit) always set every day the
        same. So the new values go to all seven days.
        """
        device_id = self.ev_device_id or self.device_id
        if not device_id:
            raise HomeAssistantError(
                "Can't set charging preferences: the EV's device ID isn't known yet"
            )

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
        """Fetch a fresh snapshot from the Kraken GraphQL API.

        With the EV's device ID known, one request fetches the devices and the
        planned dispatches. When the linked vehicle changes (E.ON smart-charges one
        car at a time and the app can switch between them) that request either
        fails or returns the old car's dispatches, so the devices are fetched on
        their own and the dispatches again for the new ID.
        """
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
            data = await self._async_query_ev(False, variables)

        ev_id = _ev_device(data).get("id")
        if not ev_id:
            data = {**data, "flexPlannedDispatches": []}
        elif ev_id != self.device_id or "flexPlannedDispatches" not in data:
            # New or changed car, or the combined query failed and the fallback
            # had no dispatches. Without this the slots would read as empty for
            # a poll and smart_charging_scheduled would flicker off.
            if ev_id != self.device_id:
                self._remember_device_id(ev_id)
            data = {**data, **await self.async_graphql_query(QUERY_DISPATCHES, {"deviceId": ev_id})}

        self._sync_device_info(_ev_device(data))
        self._update_vehicle_link_issue(data)
        if self._adaptive:
            self._adapt_interval(data)
        return _with_legacy_keys(data)

    def _adapt_interval(self, data: dict[str, Any]) -> None:
        """Choose when to poll next (adaptive polling only).

        - For ADAPTIVE_BUSY_MINUTES after the car's smart-control state or E.ON's
          plan changes (plugged in, unplugged, a new plan): every
          MIN_SCAN_INTERVAL minutes, so a new plan or a problem shows quickly.
        - While no car is plugged in and nothing is planned: ADAPTIVE_IDLE_FACTOR
          times the scan interval, up to ADAPTIVE_IDLE_MAX minutes.
        - Otherwise the scan interval.
        Never faster than every MIN_SCAN_INTERVAL minutes, never slower than the
        scan interval when it's set above ADAPTIVE_IDLE_MAX.
        """
        now = dt_util.utcnow()
        state = (_ev_device(data).get("status") or {}).get("currentState")
        plan = tuple(
            (d.get("start"), d.get("end"))
            for d in data.get("flexPlannedDispatches") or []
        )
        seen = (state, plan)
        if self._last_seen is not None and seen != self._last_seen:
            self._busy_until = now + timedelta(minutes=ADAPTIVE_BUSY_MINUTES)
        self._last_seen = seen

        base = self._scan_interval
        if self._busy_until and now < self._busy_until:
            interval = min(base, timedelta(minutes=MIN_SCAN_INTERVAL))
        elif not plan and str(state or "").upper() not in SMART_CONTROL_READY_STATES:  # pragma: no mutate: "" and "XXXX" are both not a ready state
            interval = max(base, min(base * ADAPTIVE_IDLE_FACTOR, timedelta(minutes=ADAPTIVE_IDLE_MAX)))
        else:
            interval = base
        if interval != self.update_interval:
            _LOGGER.debug("Adaptive polling: next E.ON Next poll in %s", interval)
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
            QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP if with_dispatches else QUERY_EV_DATA_NO_OCPP
        )
        return await self.async_graphql_query(query, variables)

    def _sync_device_info(self, ev: dict[str, Any]) -> None:
        """Keep the device's make and model in step with the car E.ON is linked to.

        Entities only pass DeviceInfo when they are first added, so without this
        the device would keep showing the previous car after a switch until
        Home Assistant restarts. The name is left alone: entity names hang off it.
        """
        if not ev:
            return
        registry = dr.async_get(self.hass)
        # Looked up through the entry's own devices: async_get_device by
        # identifiers is deprecated, and its replacements need a newer HA
        # than this integration supports
        identifier = (DOMAIN, self.account_number)
        device = next(
            (
                d
                for d in dr.async_entries_for_config_entry(registry, self._entry.entry_id)
                if identifier in d.identifiers
            ),
            None,
        )
        if device is None:
            return
        manufacturer = ev.get("make") or "E.ON Next"
        model = ev.get("model")
        if (device.manufacturer, device.model) != (manufacturer, model):
            registry.async_update_device(device.id, manufacturer=manufacturer, model=model)

    def _update_vehicle_link_issue(self, data: dict[str, Any]) -> None:
        """Raise a repair when E.ON reports a problem with its link to the car.

        Cleared again as soon as the alerts and the broken state are gone.
        """
        ev = _ev_device(data)
        problem = vehicle_link_problem(ev)
        issue_id = vehicle_link_issue_id(self._entry.entry_id)
        if problem:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_VEHICLE_LINK,
                translation_placeholders={
                    "vehicle": ev.get("name") or "your vehicle",
                    "details": problem,
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _remember_device_id(self, device_id: str) -> None:
        """Store the EV's device ID (first sight, or a different car was linked)."""
        self.device_id = device_id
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
            raise UpdateFailed(f"Token refresh failed — connection error: {err}") from err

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
        return await self._async_graphql(query, variables or {}, mutation=False)  # pragma: no mutate: None is falsy like False

    async def _async_graphql(
        self, query: str, variables: dict[str, Any], *, mutation: bool
    ) -> dict[str, Any]:
        """Send a query or mutation, handling tokens, CDN blocks and errors."""
        remaining = self._blocked_until - time.monotonic()
        if remaining > 0:
            raise UpdateFailed(
                "E.ON Next's CDN is blocking requests; not trying again for "
                f"{int(remaining // 60) + 1} min"  # pragma: no mutate: int(x / 60) == int(x // 60) for x > 0
            )

        try:
            await self._ensure_valid_token()
            data = await self._graphql_query(query, variables, mutation, retried=False)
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
            raise UpdateFailed(f"E.ON Next API error {err.status}: {err.message}") from err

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

        async with async_post(
            self._session, json=payload, headers=headers
        ) as response:
            if response.status == 401 and not retried:
                # Token rejected mid-session — refresh once and retry
                _LOGGER.debug("Got 401 from GraphQL; refreshing token and retrying")
                async with self._token_lock:
                    await self._do_token_refresh()
                return await self._graphql_query(query, variables, mutation, retried=True)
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
                return await self._graphql_query(query, variables, mutation, retried=True)
            msgs = [_describe_graphql_error(e) for e in result["errors"]]
            prefix = "GraphQL mutation failed" if mutation else "GraphQL errors"
            raise UpdateFailed(f"{prefix}: {'; '.join(msgs)}")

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


def _soc(value: Any) -> int | None:
    """A Decimal percentage from Kraken ("100.00") as a whole number."""
    try:
        return int(round(float(value)))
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
                "source": DISPATCH_TYPE_SOURCES.get(d.get("type"), (d.get("type") or "").lower() or None),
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


def vehicle_link_issue_id(entry_id: str) -> str:
    """The repair issue raised for this entry when E.ON loses the car."""
    return f"{ISSUE_VEHICLE_LINK}_{entry_id}"


def vehicle_link_problem(ev: dict[str, Any]) -> str | None:
    """Describe what is wrong with E.ON's link to the vehicle, or None if nothing.

    Uses E.ON's own alert messages (latest first) and the device states that mean
    E.ON can't control the car until it is reconnected in the E.ON Next app.
    """
    if not ev:
        return None
    messages = [a.get("message") for a in (ev.get("alerts") or []) if a and a.get("message")]
    state = ((ev.get("status") or {}).get("currentState") or "").upper()  # pragma: no mutate: any non-empty default is not a broken state
    if state in VEHICLE_LINK_BROKEN_STATES:
        reason = "E.ON has lost the connection to the vehicle" if state == "LOST_CONNECTION" else (
            "E.ON's authorisation with the car maker failed"
        )
        messages.append(f"{reason} ({state.lower()})")
    return "; ".join(messages) or None
