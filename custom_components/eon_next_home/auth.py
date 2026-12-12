"""Kraken API-key authentication for E.ON Next Home."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from homeassistant.helpers.aiohttp_client import SERVER_SOFTWARE

from .const import GRAPHQL_URL, MUTATION_OBTAIN_TOKEN, QUERY_ACCOUNTS

_LOGGER = logging.getLogger(__name__)

# How many times a request is repeated, on a fresh connection, after the CDN
# in front of E.ON Next refuses it
_EDGE_BLOCK_RETRIES = 2

# How long one request may take. aiohttp's default is 5 minutes, long enough
# for a stuck request to hold up a preference write or the readings import;
# a slow readings query that hits this is split up like a gateway timeout
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)

# Enough of an error page to tell a WAF block from a rate limit or a Kraken
# message, without dumping a whole HTML page into the log
_BODY_SNIPPET_LEN = 500

# Response headers worth logging when a request is refused
_DIAGNOSTIC_HEADERS = (
    "X-Kraken-Correlation-ID",
    "Retry-After",
    "Server",
    "Content-Type",
    "X-Amzn-ErrorType",
    "X-Amzn-RequestId",
    # Which CloudFront edge answered, to spot a single bad edge
    "X-Amz-Cf-Pop",
    "X-Amz-Cf-Id",
    "X-Cache",
)


class InvalidAuthError(Exception):
    """Raised when E.ON Next rejects the API key."""


def create_session() -> aiohttp.ClientSession:
    """Create the integration's own HTTP session.

    Home Assistant's shared session keeps cookies and pooled connections for
    the life of the process, so once E.ON Next's CDN starts refusing it only a
    full restart cleared it (2026-11-28 and 2026-12-03; an integration reload
    did not, and curl from the same host and IP was fine throughout). This
    session has its own connector, so nothing is shared with other
    integrations, and it never stores cookies, so every reload (and every
    CDN block, which makes the coordinator swap in a new one) starts from a
    clean slate. The API authenticates with a bearer token and needs no
    cookies.

    Must be called from the event loop, and the caller must close it.
    """
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(),
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"User-Agent": SERVER_SOFTWARE},
    )


def set_cookie_names(headers: Any) -> list[str]:
    """Return the names of the cookies a response tried to set.

    Names only: cookie values can identify a session, so they are never logged.
    """
    return [
        cookie.split("=", 1)[0].strip()  # pragma: no mutate: [0] ignores maxsplit
        for cookie in headers.getall(
            "Set-Cookie",  # pragma: no mutate: lookup is case-insensitive
            [],
        )
    ]


def is_edge_block(status: int, headers: Any) -> bool:
    """Return True for a 403 from the CDN rather than from the Kraken API.

    Kraken answers errors with JSON; a CloudFront/WAF block is an HTML page.
    """
    content_type = headers.get(
        "Content-Type",
        "",  # pragma: no mutate: "" and "XXXX" both lack "json"
    )
    return status == 403 and "json" not in content_type.lower()


@asynccontextmanager
async def async_post(
    session: aiohttp.ClientSession,
    *,
    json: dict[str, Any],
    headers: dict[str, str],
) -> AsyncIterator[aiohttp.ClientResponse]:
    """POST to the GraphQL endpoint, retrying a CDN block on a fresh connection.

    On 2026-11-28 every request from a running Home Assistant got a CloudFront
    403 for 11 hours while curl from the same host was fine, and only a restart
    fixed it. HA's shared session keeps pooled connections and cached DNS
    answers between integration reloads, so a bad edge could stick. On a CDN
    block this closes that connection, drops the cached DNS answer and tries
    again, so the next attempt resolves and connects afresh.
    """
    for attempt in range(_EDGE_BLOCK_RETRIES + 1):
        response = await session.post(
            GRAPHQL_URL, json=json, headers=headers, timeout=REQUEST_TIMEOUT
        )
        cookies = set_cookie_names(response.headers)
        if cookies:
            _LOGGER.debug("E.ON Next response set cookies (names only): %s", cookies)
        if attempt < _EDGE_BLOCK_RETRIES and is_edge_block(
            response.status, response.headers
        ):
            _LOGGER.warning(
                "E.ON Next request blocked by its CDN (HTTP 403, attempt %s of %s); "
                "retrying on a new connection. Edge: %s; cookies set (names only): %s",
                attempt + 1,
                _EDGE_BLOCK_RETRIES + 1,
                {
                    name: response.headers[name]
                    for name in _DIAGNOSTIC_HEADERS
                    if name.startswith(("X-Amz-Cf", "X-Cache"))
                    and name in response.headers
                },
                cookies,
            )
            # close() drops the connection instead of returning it to the pool
            response.close()
            connector = session.connector
            if isinstance(connector, aiohttp.TCPConnector):
                parts = urlsplit(GRAPHQL_URL)
                connector.clear_dns_cache(parts.hostname, parts.port or 443)
            continue
        try:
            yield response
        finally:
            response.release()
        return


async def async_check_response(response: aiohttp.ClientResponse, request: str) -> None:
    """Raise for a non-2xx response, logging what E.ON Next sent back.

    `request` names the call (e.g. "token exchange") so the log says which
    one failed. The raised error's message carries the start of the body, so
    it also shows up in coordinator errors.
    """
    if response.ok:
        return

    try:
        body = await response.text()
    except (aiohttp.ClientError, UnicodeDecodeError) as err:
        body = f"<unreadable body: {err}>"
    snippet = " ".join(body.split())[:_BODY_SNIPPET_LEN]
    headers = {
        name: response.headers[name]
        for name in _DIAGNOSTIC_HEADERS
        if name in response.headers
    }

    _LOGGER.warning(
        "E.ON Next %s returned HTTP %s %s; headers %s; cookies set (names only): %s; "
        "body: %s",
        request,
        response.status,
        response.reason,
        headers,
        set_cookie_names(response.headers),
        snippet or "<empty>",
    )

    raise aiohttp.ClientResponseError(
        response.request_info,
        response.history,
        status=response.status,
        message=f"{response.reason} during {request}: {snippet or '<empty body>'}",
        headers=response.headers,
    )


async def async_obtain_token(
    session: aiohttp.ClientSession, api_key: str
) -> tuple[str, int]:
    """Exchange the account API key for a Kraken token.

    Returns (token, expiry) where expiry is a Unix timestamp.
    """
    async with async_post(
        session,
        json={
            "query": MUTATION_OBTAIN_TOKEN,
            "variables": {"input": {"APIKey": api_key}},
        },
        headers={"Content-Type": "application/json"},
    ) as response:
        await async_check_response(response, "token exchange")
        result = await response.json()

    data = (result.get("data") or {}).get("obtainKrakenToken")
    if result.get("errors") or not data:
        # Any error minting a token from a key means the key is wrong or revoked
        # (or API access is disabled on the account, KT-CT-11334)
        raise InvalidAuthError(
            "; ".join(e.get("message", "unknown") for e in result.get("errors", []))
        )

    return data["token"], int(data["payload"]["exp"])


async def async_get_account_numbers(
    session: aiohttp.ClientSession, token: str
) -> list[str]:
    """Return every account number visible to this token.

    A login can see several accounts, e.g. an import account plus a separate
    solar export account, so the caller must let the user choose.
    """
    async with async_post(
        session,
        json={"query": QUERY_ACCOUNTS},
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    ) as response:
        await async_check_response(response, "account lookup")
        result: dict[str, Any] = await response.json()

    accounts = ((result.get("data") or {}).get("viewer") or {}).get("accounts") or []
    numbers = [a["number"] for a in accounts if a.get("number")]
    if not numbers:
        raise InvalidAuthError("No E.ON Next accounts found for this API key")

    return numbers
