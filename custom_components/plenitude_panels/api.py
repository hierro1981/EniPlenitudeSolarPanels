"""API client for Plenitude Solar Panels."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from secrets import choice
from string import ascii_letters, digits
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import (
    BASE_URL,
    CONF_COOKIE,
    DEFAULT_USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)


class PlenitudeApiError(Exception):
    """Base exception for a Plenitude API error."""


class PlenitudeInitTimeoutError(PlenitudeApiError):
    """The browser session initialization request timed out."""


class PlenitudeAuthError(PlenitudeApiError):
    """Raised when Plenitude credentials are invalid or expired."""


class PlenitudeSessionRejectedError(PlenitudeAuthError):
    """HTTP 406 rejects the request without proving the cookie has expired."""


class PlenitudeApi:
    """Client which retrieves and refreshes the Plenitude panel session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        cookie: str,
        account_id: str,
        supply_id: str,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._session = session
        self._cookie = cookie
        self._account_id = account_id
        self._supply_id = supply_id
        if "\r" in user_agent or "\n" in user_agent:
            raise PlenitudeApiError("User-Agent must be a single header value")
        self._user_agent = user_agent.strip() or DEFAULT_USER_AGENT
        self._session_source_cookie: str | None = None

    @property
    def session_data(self) -> dict[str, str]:
        """Return updated session values suitable for ConfigEntry persistence."""
        return {
            CONF_COOKIE: self._cookie,
        }

    @property
    def session_changed(self) -> bool:
        """Whether a renewed session still needs persistence."""
        return self._session_source_cookie is not None

    def mark_session_persisted(self) -> None:
        """Mark the in-memory credentials as persisted."""
        self._session_source_cookie = None

    @property
    def session_source_cookie(self) -> str | None:
        """Return the cookie from which the pending GAESA rotation started."""
        return self._session_source_cookie

    @staticmethod
    def _merge_cookies(cookie: str, updates: dict[str, str | None]) -> str:
        cookies: dict[str, str] = {}
        for item in cookie.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name:
                cookies[name] = value
        for name, value in updates.items():
            if value is None:
                cookies.pop(name, None)
            else:
                cookies[name] = value
        return "; ".join(f"{name}={value}" for name, value in cookies.items())

    @staticmethod
    def _cookie_is_deleted(attributes: dict[str, str]) -> bool:
        """Return whether a Set-Cookie instruction removes a cookie."""
        max_age = attributes.get("max-age", "")
        if max_age:
            try:
                return int(max_age) <= 0
            except ValueError:
                pass
        expires = attributes.get("expires", "")
        if expires:
            try:
                return parsedate_to_datetime(expires).astimezone(UTC) <= datetime.now(UTC)
            except (TypeError, ValueError):
                pass
        return False

    @classmethod
    def _set_cookie_updates(
        cls, response: aiohttp.ClientResponse
    ) -> dict[str, str | None]:
        """Read raw Set-Cookie headers without rejecting nonstandard Expires dates."""
        updates: dict[str, str | None] = {}
        for header in response.headers.getall("Set-Cookie", []):
            pair, _, attributes_text = header.partition(";")
            name, separator, value = pair.strip().partition("=")
            if not separator or not name:
                continue
            attributes: dict[str, str] = {}
            for attribute in attributes_text.split(";"):
                attribute_name, attribute_separator, attribute_value = attribute.strip().partition("=")
                if attribute_name:
                    attributes[attribute_name.lower()] = (
                        attribute_value if attribute_separator else ""
                    )
            updates[name] = None if cls._cookie_is_deleted(attributes) else value
        return updates

    def _apply_cookie_updates(self, updates: dict[str, str | None]) -> None:
        """Apply browser cookie changes while retaining the original persistence guard."""
        updated_cookie = self._merge_cookies(self._cookie, updates)
        if updated_cookie == self._cookie:
            return
        if not self.session_changed:
            self._session_source_cookie = self._cookie
        self._cookie = updated_cookie

    @staticmethod
    def _log_hash() -> str:
        """Generate the 22-character alphanumeric value used by the portal."""
        return "".join(choice(ascii_letters + digits) for _ in range(22))

    def _headers(self) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
            "cache-control": "no-cache, no-store",
            "cookie": self._cookie,
            "pragma": "no-cache",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "user-agent": self._user_agent,
        }
        chromium = re.search(r"(?:Chrome|Chromium)/(\d+)", self._user_agent)
        # Safari and Firefox do not send Chromium client hints.
        if chromium:
            version = chromium.group(1)
            edge = re.search(r"Edg(?:A)?/(\d+)", self._user_agent)
            brand, brand_version = (
                ("Microsoft Edge", edge.group(1)) if edge else ("Google Chrome", version)
            )
            headers["sec-ch-ua"] = (
                f'"{brand}";v="{brand_version}", "Chromium";v="{version}", '
                '"Not(A:Brand";v="24"'
            )
            headers["sec-ch-ua-mobile"] = "?1" if "Mobile" in self._user_agent else "?0"
            for marker, platform in (
                ("Android", "Android"), ("Windows", "Windows"),
                ("CrOS", "Chrome OS"), ("Macintosh", "macOS"), ("Linux", "Linux"),
            ):
                if marker in self._user_agent:
                    headers["sec-ch-ua-platform"] = f'"{platform}"'
                    break
        return headers

    @staticmethod
    def _validate_payload(endpoint: str, body: str, mime: str, day: date | None):
        """Validate each endpoint before adopting any of its cookies."""
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            # Some expiry responses are plain text despite a JSON content type.
            if body and (mime == "application/json" or mime.endswith("+json")) and body.strip().lower() != "jwe scaduto":
                raise
            payload = body
        # Explicit expiry wins across both provider fields. Ignore panel labels.
        fields = (payload.get("error"), payload.get("message")) if isinstance(payload, dict) else (payload,)
        messages = [field.lower() for field in fields if isinstance(field, str)]
        if any("jwe scaduto" in message for message in messages):
            raise PlenitudeAuthError("Plenitude session expired")
        if any("request timeout" in message for message in messages):
            raise PlenitudeApiError("Plenitude reported a request timeout")
        if endpoint == "init":
            if isinstance(payload, str) and re.search(
                r"<(?:!doctype\s+html|[a-z][a-z0-9-]*)(?=[\s/>])[^>]*>", payload, re.I
            ):
                raise PlenitudeApiError("Unexpected HTML during session initialization")
            return None
        if endpoint == "aggregate":
            from homeassistant.util import dt as dt_util
            from .recovery import aggregate_intervals

            if not isinstance(payload, dict) or day is None:
                raise PlenitudeApiError("Invalid aggregate production response")
            aggregate_intervals(payload, day, dt_util.get_default_time_zone(), require_complete=False)
            return payload
        panels = payload.get("panels") if isinstance(payload, dict) else payload
        if endpoint == "details" and not isinstance(payload, dict):
            raise PlenitudeApiError("Invalid panel details")
        if not isinstance(panels, list):
            raise PlenitudeApiError("Missing panel list")
        # Keep the original value for the wire, index both lists by their Store key.
        indexed = {}
        for panel in panels:
            identifier = panel.get("identifier") if isinstance(panel, dict) else None
            if type(identifier) not in (str, int) or not identifier or not str(identifier).strip():
                raise PlenitudeApiError("Invalid panel identifier")
            key = str(identifier)
            if key in indexed:
                raise PlenitudeApiError("Duplicate panel identifier")
            indexed[key] = panel
        return indexed

    async def _json_request(
        self, method: str, url: str, endpoint: str, *, day: date | None = None, **kwargs: Any
    ) -> Any:
        """Classify status before reading a possibly incomplete error response."""
        try:
            kwargs.update(timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False)
            request = (
                self._session.get(url, **kwargs) if endpoint == "init"
                else self._session.request(method, url, **kwargs)
            )
            async with request as response:
                status = response.status
                if status in (401, 403):
                    raise PlenitudeAuthError("Plenitude session rejected")
                if status == 406:
                    _LOGGER.warning("Plenitude %s rejected the request (HTTP 406)", endpoint)
                    raise PlenitudeSessionRejectedError("Plenitude rejected the browser request (HTTP 406)")
                if not 200 <= status < 300:
                    raise PlenitudeApiError(f"Plenitude returned HTTP {status}")
                body = await response.text()
                payload = self._validate_payload(endpoint, body, response.content_type, day)
                updates = self._set_cookie_updates(response)
        except (ValueError, LookupError, TypeError, OverflowError):
            raise PlenitudeApiError(f"Invalid Plenitude {endpoint} response") from None
        except TimeoutError:
            if endpoint == "init":
                raise PlenitudeInitTimeoutError("Plenitude init request timed out") from None
            raise PlenitudeApiError(f"Plenitude {endpoint} request timed out") from None
        except aiohttp.ClientError:
            raise PlenitudeApiError(f"Unable to read Plenitude {endpoint} response") from None
        if updates:
            self._apply_cookie_updates(updates)
        return payload

    async def async_initialize_session(self) -> None:
        """Apply cookie updates from c360/init using the active browser session."""
        url = f"{BASE_URL}/serviceDAp/api/c360/init?logHash={self._log_hash()}&channel=PORTAL"
        await self._json_request(
            "GET", url, "init", headers={**self._headers(), "referer": f"{BASE_URL}/my-eni/home"},
        )

    def _endpoint_url(self, endpoint: str) -> str:
        account_id = quote(self._account_id, safe="")
        supply_id = quote(self._supply_id, safe="")
        return (
            f"{BASE_URL}/serviceDAp/api/pannelli-services/v1/accounts/{account_id}"
            f"/supply/{supply_id}/{endpoint}?logHash={self._log_hash()}&channel=PORTAL"
        )

    async def _async_fetch_panels_once(self) -> list[dict[str, Any]]:
        details = await self._json_request(
            "GET",
            self._endpoint_url("details"),
            "details",
            headers={**self._headers(), "referer": f"{BASE_URL}/my-eni/home"},
        )
        requested_panels = [
            {key: panel.get(key) for key in ("identifier", "position", "power")}
            for panel in details.values()
        ]
        production = await self._json_request(
            "POST",
            self._endpoint_url("instant-production"),
            "production",
            headers={
                **self._headers(),
                "content-type": "application/json",
                "referer": f"{BASE_URL}/my-eni/home",
            },
            json=requested_panels,
        )
        return [
            {**panel, **production.get(key, {}), "identifier": key}
            for key, panel in details.items()
        ]

    async def _fetch_with_renewal(self, fetch):
        """Renew once for confirmed expiry. A refusal alone never starts renewal."""
        try:
            return await fetch()
        except PlenitudeSessionRejectedError:
            raise
        except PlenitudeAuthError:
            _LOGGER.debug("Plenitude session expired; initializing it")
        try:
            await self.async_initialize_session()
            return await fetch()
        except PlenitudeSessionRejectedError as err:
            raise PlenitudeAuthError("Plenitude session renewal rejected") from err

    async def async_fetch_panels(self) -> list[dict[str, Any]]:
        """Fetch panel metadata and production."""
        return await self._fetch_with_renewal(self._async_fetch_panels_once)

    async def async_fetch_daily_production(self, pod: str, day: date) -> dict[str, Any]:
        """Fetch the portal's aggregate quarter-hour energy for a completed day."""
        url = (
            f"{BASE_URL}/serviceDAp/api/pannelli-services/v1/accounts/"
            f"{quote(self._account_id, safe='')}/pod/{quote(pod, safe='')}"
            "/productions-consumes"
        )
        params = {
            "granularity": "QUARTER_HOURS",
            "start-date": f"{day.isoformat()}T00:00:00.000Z",
            "end-date": f"{day.isoformat()}T00:00:00.000Z",
            "logHash": self._log_hash(),
            "channel": "PORTAL",
        }

        async def fetch():
            return await self._json_request(
                "GET", url, "aggregate", day=day, params=params,
                headers={**self._headers(), "referer": f"{BASE_URL}/my-eni/home"},
            )

        return await self._fetch_with_renewal(fetch)
