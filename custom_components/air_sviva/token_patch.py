# Copyright (c) 2024 GuyKh
#
# See LICENSE for license details.
"""
Workaround for the air.sviva.gov.il guest login change (December 2026).

air-sviva-api 0.0.5 can no longer get a guest token:

* ``POST /Account/GetApiToken`` now enforces ASP.NET anti-forgery. It needs the
  ``__RequestVerificationToken`` cookie and the ``x-RequestVerificationToken``
  header, both taken from the ``AntiForgeryAjax.initialize`` block of the main
  page. Without them the server answers 403 with an empty body.
* ``POST /v1/GenerateToken`` returns the JWT in the ``X-Access-Token`` cookie.
  The response body is only the expiry in minutes (e.g. ``60``).
* The data endpoints (``/v1/envista/...``) read the JWT from the
  ``X-Access-Token`` cookie. With only ``Authorization: JwtToken <jwt>`` they
  answer ``406 Not Acceptable - Unauthorized``.

This module replaces ``air_sviva_api.data.generate_token`` with a version that
does the same handshake the website does. ``SvivaAirClient.generate_token`` and
``refresh_token`` call it through the module, so they pick up the replacement.
It also makes ``SvivaAirClient`` send the JWT as the ``X-Access-Token`` cookie.
Remove it once the library is fixed upstream (GuyKh/py-air-sviva-api#28).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import aiohttp
from air_sviva_api import data as api_data
from air_sviva_api.client import SvivaAirClient
from air_sviva_api.const import GENERATE_TOKEN_URL, GET_API_TOKEN_URL, MAIN_URL
from air_sviva_api.models.exceptions import SvivaAirError
from yarl import URL

if TYPE_CHECKING:
    from aiohttp import ClientSession

_LOGGER = logging.getLogger(__name__)

_COOKIE_TOKEN_RE = re.compile(r"cookieToken:\s*'([^']+)'")
_FORM_TOKEN_RE = re.compile(r"formToken:\s*'([^']+)'")
_PAGE_API_TOKEN_RE = re.compile(r"\"Authorization\":\s*'ApiToken\s+([^']+)'")
_ANTIFORGERY_COOKIE = "__RequestVerificationToken"
_JWT_COOKIE = "X-Access-Token"
_TIMEOUT = aiohttp.ClientTimeout(total=30)

_state = {"applied": False}


async def _get_api_token(
    handshake: ClientSession,
    html: str,
    user_agent: str,
) -> str:
    """Get the guest ApiToken, sending the anti-forgery tokens from the page."""
    cookie_token = _COOKIE_TOKEN_RE.search(html)
    form_token = _FORM_TOKEN_RE.search(html)
    if cookie_token and form_token:
        handshake.cookie_jar.update_cookies(
            {_ANTIFORGERY_COOKIE: cookie_token.group(1)}, URL(MAIN_URL)
        )
        headers = {
            "user-agent": user_agent,
            "accept": "application/json, text/javascript, */*; q=0.01",
            "origin": MAIN_URL.rstrip("/"),
            "referer": MAIN_URL,
            "x-requested-with": "XMLHttpRequest",
            "x-requestverificationtoken": form_token.group(1),
        }
        async with handshake.post(
            GET_API_TOKEN_URL, json={"userName": "Guest"}, headers=headers
        ) as resp:
            body = (await resp.text()).strip().replace('"', "")
            if resp.status == 200 and body:
                return body
            _LOGGER.debug("GetApiToken returned status %s", resp.status)
    else:
        _LOGGER.debug("Anti-forgery tokens not found on the main page")

    # Fallback: the main page also embeds the guest ApiToken in WebConfig.
    page_token = _PAGE_API_TOKEN_RE.search(html)
    if page_token:
        return page_token.group(1)
    raise SvivaAirError(403, "Could not get a guest API token from air.sviva.gov.il")


async def _generate_token(
    session: ClientSession,  # noqa: ARG001
    headers: dict[str, str],
    existing_jwt_token: str | None = None,  # noqa: ARG001
) -> str:
    """
    Get a fresh JWT the way the website does.

    Uses its own short-lived session, so the site's cookies don't depend on the
    cookie jar of Home Assistant's shared session. A refresh does the full
    handshake again, so ``existing_jwt_token`` isn't needed.
    """
    user_agent = headers.get("user-agent", "")
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(), timeout=_TIMEOUT
    ) as handshake:
        async with handshake.get(
            MAIN_URL,
            headers={"user-agent": user_agent, "accept": "text/html"},
        ) as resp:
            if resp.status != 200:
                raise SvivaAirError(
                    resp.status, f"Main page returned status {resp.status}"
                )
            html = await resp.text()

        api_token = await _get_api_token(handshake, html, user_agent)

        generate_headers = {
            key: value
            for key, value in headers.items()
            if key.lower() != "x-requestverificationtoken"
        }
        generate_headers["accept"] = "application/json"
        generate_headers["authorization"] = f"ApiToken {api_token}"
        generate_headers["origin"] = MAIN_URL.rstrip("/")
        generate_headers["referer"] = MAIN_URL

        async with handshake.post(
            GENERATE_TOKEN_URL, json={}, headers=generate_headers
        ) as resp:
            if resp.status != 200:
                raise SvivaAirError(
                    resp.status, f"GenerateToken returned status {resp.status}"
                )
            jwt_cookie = resp.cookies.get(_JWT_COOKIE)
            if jwt_cookie is not None and jwt_cookie.value:
                return jwt_cookie.value
            body = (await resp.text()).strip().strip('"')
            if body.count(".") == 2:
                return body
            raise SvivaAirError(-1, "GenerateToken response has no X-Access-Token")


def apply() -> None:
    """Patch air-sviva-api 0.0.5 to use the website's current auth flow."""
    if _state["applied"]:
        return
    api_data.generate_token = _generate_token

    original_auth_headers = SvivaAirClient._ensure_auth_headers  # noqa: SLF001

    async def _ensure_auth_headers(self: SvivaAirClient) -> dict[str, str]:
        headers = await original_auth_headers(self)
        token = self._auth_token
        if token:
            headers["cookie"] = f"{_JWT_COOKIE}={token}"
        return headers

    SvivaAirClient._ensure_auth_headers = _ensure_auth_headers  # type: ignore[method-assign] # noqa: SLF001
    _state["applied"] = True
    _LOGGER.debug("Patched air-sviva-api token flow and auth headers")
