"""Config flow for E.ON Next Home."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_API_KEY
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .auth import InvalidAuthError, async_get_account_numbers, async_obtain_token
from .const import (
    CONF_ACCOUNT_NUMBER,
    CONF_ADAPTIVE_POLLING,
    CONF_CONSUMPTION_STORAGE,
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
    STORAGE_BOTH,
    STORAGE_HALF_HOURLY,
    STORAGE_HOURLY,
    consumption_storage_mode,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): str,
    }
)


class EonNextHomeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for E.ON Next Home."""

    VERSION = 1
    # 2: entries made before it keep a device named after the car (see
    # CONF_NAME_DEVICE_AFTER_VEHICLE and async_migrate_entry)
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialise flow state."""
        self._auth_data: dict[str, Any] = {}
        self._account_numbers: list[str] = []

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> EonNextHomeOptionsFlow:
        """Return the options flow handler."""
        return EonNextHomeOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step — ask for the account API key."""
        errors: dict[str, str] = {}

        if user_input is not None:
            auth_data = await self._try_authenticate(user_input[CONF_API_KEY], errors)
            if auth_data is not None:
                self._auth_data = auth_data
                if len(self._account_numbers) == 1:
                    return await self._async_create_entry(self._account_numbers[0])
                return await self.async_step_account()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let the user pick which account to use when the login has several."""
        if user_input is not None:
            return await self._async_create_entry(user_input[CONF_ACCOUNT_NUMBER])

        return self.async_show_form(
            step_id="account",
            data_schema=self._account_schema(self._account_numbers[0]),
        )

    async def _async_create_entry(self, account_number: str) -> FlowResult:
        """Create the entry for the chosen account."""
        # Prevent the same account being added twice
        await self.async_set_unique_id(account_number)
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=f"E.ON Next Home ({account_number})",
            data={**self._auth_data, CONF_ACCOUNT_NUMBER: account_number},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Start reauth when the coordinator raises ConfigEntryAuthFailed."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask the user for a (new) account API key."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            auth_data = await self._try_authenticate(user_input[CONF_API_KEY], errors)
            if auth_data is not None:
                # Don't let the user swap the entry over to a different account
                if reauth_entry.data[CONF_ACCOUNT_NUMBER] not in self._account_numbers:
                    return self.async_abort(reason="wrong_account")
                auth_data[CONF_ACCOUNT_NUMBER] = reauth_entry.data[CONF_ACCOUNT_NUMBER]

                # Replace (not merge) the data so pre-API-key credentials are dropped
                data = dict(auth_data)
                if device_id := reauth_entry.data.get(CONF_DEVICE_ID):
                    data[CONF_DEVICE_ID] = device_id
                # An entry migrated from minor version 1 keeps its device named
                # after the car; that migration won't run again to restore this
                if reauth_entry.data.get(CONF_NAME_DEVICE_AFTER_VEHICLE):
                    data[CONF_NAME_DEVICE_AFTER_VEHICLE] = True

                return self.async_update_reload_and_abort(reauth_entry, data=data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Switch an existing entry to another account on the same login."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if not self._account_numbers:
            auth_data = await self._try_authenticate(
                entry.data.get(CONF_API_KEY, ""), errors
            )
            if auth_data is None:
                return self.async_abort(reason=errors.get("base", "unknown"))

        if user_input is not None:
            account_number = user_input[CONF_ACCOUNT_NUMBER]
            await self.async_set_unique_id(account_number)
            self._abort_if_unique_id_configured()
            data = {**entry.data, CONF_ACCOUNT_NUMBER: account_number}
            # The cached device belongs to the old account
            data.pop(CONF_DEVICE_ID, None)
            return self.async_update_reload_and_abort(
                entry,
                unique_id=account_number,
                title=f"E.ON Next Home ({account_number})",
                data=data,
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._account_schema(entry.data[CONF_ACCOUNT_NUMBER]),
        )

    def _account_schema(self, default: str) -> vol.Schema:
        """Dropdown of the accounts this login can see."""
        return vol.Schema(
            {
                vol.Required(CONF_ACCOUNT_NUMBER, default=default): SelectSelector(
                    SelectSelectorConfig(
                        options=self._account_numbers,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )

    async def _try_authenticate(
        self, api_key: str, errors: dict[str, str]
    ) -> dict[str, Any] | None:
        """Validate the API key; return entry data, or None with errors filled in."""
        api_key = api_key.strip()
        session = async_get_clientsession(self.hass)
        try:
            token, expiry = await async_obtain_token(session, api_key)
            self._account_numbers = await async_get_account_numbers(session, token)
        except aiohttp.ClientConnectionError:
            errors["base"] = "cannot_connect"
        except InvalidAuthError as err:
            _LOGGER.debug("E.ON Next rejected the API key: %s", err)
            errors["base"] = "invalid_auth"
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception during E.ON Next authentication")
            errors["base"] = "unknown"
        else:
            return {
                CONF_API_KEY: api_key,
                CONF_TOKEN: token,
                CONF_TOKEN_EXPIRY: expiry,
            }
        return None


class EonNextHomeOptionsFlow(config_entries.OptionsFlow):
    """Handle options for E.ON Next Home — shown when the user clicks Configure."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the options form."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_interval = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        current_adaptive = self.config_entry.options.get(CONF_ADAPTIVE_POLLING, False)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=current_interval,
                    ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL)),
                    vol.Required(CONF_ADAPTIVE_POLLING, default=current_adaptive): bool,
                    vol.Required(
                        CONF_CONSUMPTION_STORAGE,
                        default=consumption_storage_mode(self.config_entry.options),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[STORAGE_HOURLY, STORAGE_HALF_HOURLY, STORAGE_BOTH],
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_CONSUMPTION_STORAGE,
                        )
                    ),
                }
            ),
        )
