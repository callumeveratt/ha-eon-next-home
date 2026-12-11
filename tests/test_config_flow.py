"""The config flow: setup, picking an account, reauth, reconfigure and options."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eon_next_home.auth import InvalidAuthError
from custom_components.eon_next_home.const import (
    CONF_ACCOUNT_NUMBER,
    CONF_ADAPTIVE_POLLING,
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

FLOW = "custom_components.eon_next_home.config_flow"

pytestmark = pytest.mark.usefixtures("recorder_mock", "enable_custom_integrations")


@pytest.fixture(autouse=True)
def no_setup() -> Iterator[AsyncMock]:
    """Creating or reloading an entry doesn't talk to E.ON."""
    with patch(
        "custom_components.eon_next_home.async_setup_entry",
        AsyncMock(return_value=True),
    ) as setup:
        yield setup


@pytest.fixture
def eon() -> Iterator[tuple[AsyncMock, AsyncMock]]:
    """E.ON answering a key with a token, and the token with its accounts."""
    with (
        patch(
            f"{FLOW}.async_obtain_token", AsyncMock(return_value=("tok", 1234))
        ) as token,
        patch(
            f"{FLOW}.async_get_account_numbers", AsyncMock(return_value=["A-1"])
        ) as accounts,
    ):
        yield token, accounts


def _fields(result: dict) -> dict:
    """A form's fields: name -> (default, options of a dropdown)."""
    out = {}
    for key, value in result["data_schema"].schema.items():
        default = key.default() if callable(key.default) else None
        options = getattr(getattr(value, "config", None), "get", lambda _: None)(
            "options"
        )
        out[str(key)] = (default, options)
    return out


def _entry(hass: HomeAssistant, account: str = "A-1", **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=account,
        title=f"E.ON Next Home ({account})",
        version=1,
        minor_version=2,
        data={
            CONF_API_KEY: "sk_old",
            CONF_TOKEN: "old",
            CONF_TOKEN_EXPIRY: 1,
            CONF_ACCOUNT_NUMBER: account,
            **data,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _start(hass: HomeAssistant) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )


# ── Setting up ───────────────────────────────────────────────────────────────


async def test_one_account_is_set_up_straight_away(hass, eon) -> None:
    token, accounts = eon
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert _fields(result) == {CONF_API_KEY: (None, None)}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "  sk_live  "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "E.ON Next Home (A-1)"
    assert result["data"] == {
        CONF_API_KEY: "sk_live",
        CONF_TOKEN: "tok",
        CONF_TOKEN_EXPIRY: 1234,
        CONF_ACCOUNT_NUMBER: "A-1",
    }
    assert result["result"].unique_id == "A-1"
    # The key is trimmed before it's tried, not just before it's stored, and
    # the token it gives is what looks the accounts up, on HA's own session
    session = async_get_clientsession(hass)
    assert token.await_args.args == (session, "sk_live")
    assert accounts.await_args.args == (session, "tok")


async def test_several_accounts_ask_which(hass, eon) -> None:
    _, accounts = eon
    accounts.return_value = ["A-1", "A-2"]
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_live"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "account"
    assert _fields(result) == {CONF_ACCOUNT_NUMBER: ("A-1", ["A-1", "A-2"])}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-2"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ACCOUNT_NUMBER] == "A-2"
    assert result["result"].unique_id == "A-2"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (InvalidAuthError("bad key"), "invalid_auth"),
        (aiohttp.ClientConnectionError("reset"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
        # E.ON's CDN refusing the request says nothing about the key
        (aiohttp.ClientResponseError(MagicMock(), (), status=403), "cannot_connect"),
        (aiohttp.ClientPayloadError("dropped"), "cannot_connect"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_a_failed_check_says_why_and_can_be_tried_again(
    hass, eon, error, reason
) -> None:
    token, _ = eon
    token.side_effect = error
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_live"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}

    token.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_live"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_an_account_already_set_up_is_refused(hass, eon) -> None:
    _entry(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_live"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# ── Reauth ───────────────────────────────────────────────────────────────────


async def test_reauth_replaces_the_credentials_and_keeps_the_car(hass, eon) -> None:
    entry = _entry(
        hass,
        **{
            CONF_DEVICE_ID: "dev1",
            CONF_NAME_DEVICE_AFTER_VEHICLE: True,
            "email": "old sign-in",
        },
    )
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert _fields(result) == {CONF_API_KEY: (None, None)}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # Old credentials dropped, the car and the device-naming choice kept
    assert dict(entry.data) == {
        CONF_API_KEY: "sk_new",
        CONF_TOKEN: "tok",
        CONF_TOKEN_EXPIRY: 1234,
        CONF_ACCOUNT_NUMBER: "A-1",
        CONF_DEVICE_ID: "dev1",
        CONF_NAME_DEVICE_AFTER_VEHICLE: True,
    }


async def test_reauth_with_a_key_for_other_accounts_is_refused(hass, eon) -> None:
    _, accounts = eon
    accounts.return_value = ["A-9"]
    entry = _entry(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_other"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_API_KEY] == "sk_old"


async def test_reauth_with_a_rejected_key_asks_again(hass, eon) -> None:
    token, _ = eon
    token.side_effect = InvalidAuthError("bad key")
    entry = _entry(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "sk_bad"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


# ── Reconfigure ──────────────────────────────────────────────────────────────


async def test_reconfigure_keeping_the_same_account_changes_nothing(
    hass, eon, no_setup
) -> None:
    _, accounts = eon
    accounts.return_value = ["A-1", "A-2"]
    entry = _entry(hass, account="A-2", **{CONF_DEVICE_ID: "dev1"})
    before = dict(entry.data)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    # Starts on the entry's own account, with every account the key can see
    assert _fields(result) == {CONF_ACCOUNT_NUMBER: ("A-2", ["A-1", "A-2"])}
    no_setup.reset_mock()

    # Submitting it as it is
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-2"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.data) == before
    no_setup.assert_not_awaited()


@pytest.mark.parametrize("car", [{CONF_DEVICE_ID: "dev1"}, {}])
async def test_reconfigure_moves_the_entry_to_another_account(hass, eon, car) -> None:
    # With or without a car seen on the old account
    _, accounts = eon
    accounts.return_value = ["A-1", "A-2"]
    entry = _entry(hass, **car)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-2"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == "A-2"
    assert entry.title == "E.ON Next Home (A-2)"
    assert entry.data[CONF_ACCOUNT_NUMBER] == "A-2"
    # The car belonged to the old account
    assert CONF_DEVICE_ID not in entry.data


async def test_reconfigure_to_an_account_set_up_elsewhere_is_refused(hass, eon) -> None:
    _, accounts = eon
    accounts.return_value = ["A-1", "A-2"]
    entry = _entry(hass)
    _entry(hass, "A-2")
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-2"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_ACCOUNT_NUMBER] == "A-1"


async def test_reconfigure_stops_if_the_saved_key_no_longer_works(hass, eon) -> None:
    token, _ = eon
    token.side_effect = InvalidAuthError("revoked")
    entry = _entry(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_auth"
    assert token.await_args.args[1] == "sk_old"


async def test_reconfigure_of_an_entry_without_a_key_needs_reauth_first(
    hass, eon
) -> None:
    # Made before API keys: it has no key to look the accounts up with
    token, _ = eon
    token.side_effect = InvalidAuthError("no key")
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != CONF_API_KEY}
    )
    result = await entry.start_reconfigure_flow(hass)
    assert result["reason"] == "invalid_auth"
    assert token.await_args.args[1] == ""


# ── Options ──────────────────────────────────────────────────────────────────


async def test_options_start_from_the_defaults_and_are_saved(hass) -> None:
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    defaults = {key.schema: key.default() for key in result["data_schema"].schema}
    assert defaults == {
        CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
        CONF_ADAPTIVE_POLLING: False,
    }

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 5, CONF_ADAPTIVE_POLLING: True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == {CONF_SCAN_INTERVAL: 5, CONF_ADAPTIVE_POLLING: True}


async def test_options_refuse_an_interval_below_the_minimum(hass) -> None:
    import voluptuous as vol

    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(vol.Invalid):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: 1, CONF_ADAPTIVE_POLLING: False}
        )
