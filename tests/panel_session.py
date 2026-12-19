"""Synthetic portal responses and isolated config-entry setup."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntryState, current_entry
from multidict import CIMultiDict

from custom_components.plenitude_panels import async_setup_entry
from custom_components.plenitude_panels.const import DOMAIN

DATA = {"cookie": "GAESA=private", "account_id": "account", "supply_id": "supply"}


def response(body, status=200, cookies=(), *, mime="application/json", raw=False, failure=None):
    headers = CIMultiDict(("Set-Cookie", cookie) for cookie in cookies)
    result = SimpleNamespace(
        status=status, headers=headers, content_type=mime,
        text=AsyncMock(return_value=body if raw else json.dumps(body), side_effect=failure),
    )
    return AsyncMock(__aenter__=AsyncMock(return_value=result))


DETAILS = {"panels": [{"identifier": "a", "power": 0.4}]}
PRODUCTION = [{"identifier": "a", "instantProductionWh": 120}]


@contextmanager
def runtime(**settings):
    """Use real HA coordinator and client logic with isolated I/O and a controlled clock."""
    entry = SimpleNamespace(
        data={**DATA, **settings}, entry_id="test", unique_id="test", async_on_unload=Mock(),
        state=ConfigEntryState.SETUP_IN_PROGRESS, async_start_reauth_if_available=Mock(), async_start_reauth=Mock(),
    )
    hass = Mock(data={}, is_stopping=False)
    hass.config.components = set()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    session = Mock()
    session.get.return_value = response({})
    token = current_entry.set(entry)
    try:
        with (
            patch("custom_components.plenitude_panels.async_create_clientsession", return_value=session),
            patch("custom_components.plenitude_panels.production_limit.Store") as limits,
            patch("custom_components.plenitude_panels.recovery.Store") as store,
            patch("custom_components.plenitude_panels.coordinator.datetime") as clock,
            patch("homeassistant.helpers.frame.report_usage"),
        ):
            for factory in (limits, store):
                factory.return_value.async_load = AsyncMock(return_value=None)
                factory.return_value.async_save = AsyncMock()

            async def save(state):
                store.return_value.async_load.return_value = json.loads(json.dumps(state))

            store.return_value.async_save.side_effect = save
            clock.now.return_value = datetime(2026, 11, 3, 11, tzinfo=UTC)
            yield hass, entry, session, clock
    finally:
        current_entry.reset(token)


async def start_entry(hass, entry, session):
    session.request.side_effect = [response(DETAILS), response(PRODUCTION)]
    assert await async_setup_entry(hass, entry)
    session.reset_mock()
    return hass.data[DOMAIN][entry.entry_id]
