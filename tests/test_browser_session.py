"""Verify browser identity and rejected-session handling without live credentials."""

import asyncio
import logging
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous as vol
from aiohttp import ClientPayloadError, ClientRequest, DummyCookieJar, ServerTimeoutError
from yarl import URL
try:
    from probatio import to_field_list as serialize_schema
except ImportError:
    from voluptuous_serialize import convert as serialize_schema
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.plenitude_panels.api import (
    PlenitudeApi,
    PlenitudeApiError,
    PlenitudeAuthError,
    PlenitudeInitTimeoutError,
    PlenitudeSessionRejectedError,
)
from custom_components.plenitude_panels.config_flow import (
    PlenitudePanelsConfigFlow,
    PlenitudePanelsOptionsFlow,
    _entry_data,
    _reauth_schema,
    _schema,
    _validate,
)
from custom_components.plenitude_panels.const import DEFAULT_USER_AGENT
from custom_components.plenitude_panels import async_setup_entry
from homeassistant.exceptions import ConfigEntryAuthFailed

from panel_session import DATA, DETAILS, PRODUCTION, response, runtime, start_entry


@pytest.mark.parametrize(("ua", "version", "platform", "mobile"), [
    (DEFAULT_USER_AGENT, "156", "Windows", "?0"),
    ("Mozilla/5.0 (Linux; Android 14) Chrome/157.0.0.0 Mobile Safari/537.36", "157", "Android", "?1"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/154.0.0.0 Safari/537.36", "154", "macOS", "?0"),
])
def test_identity_headers_follow_browser(ua, version, platform, mobile):
    headers = PlenitudeApi(None, "cookie", "account", "supply", ua)._headers()
    assert headers["user-agent"] == ua
    assert f'"Chromium";v="{version}"' in headers["sec-ch-ua"]
    assert headers["sec-ch-ua-platform"] == f'"{platform}"'
    assert headers["sec-ch-ua-mobile"] == mobile


def test_non_chromium_browser_does_not_claim_chrome():
    ua = "Mozilla/5.0 (Macintosh) Version/18.0 Safari/605.1.15"
    headers = PlenitudeApi(None, "cookie", "account", "supply", ua)._headers()
    assert headers["user-agent"] == ua
    assert not any(key.startswith("sec-ch-ua") for key in headers)


def test_all_endpoints_use_identity_and_successful_cookie_rotation():
    async def run():
        ua = DEFAULT_USER_AGENT.replace("156.", "157.")
        session = Mock()
        session.get.return_value = response({}, cookies=["GAESA=renewed; Path=/"])
        session.request.side_effect = [
            response({"panels": [{"identifier": "one", "power": 400, "position": "Request Timeout / JWE scaduto"}]}),
            response({"panels": [{"identifier": "one", "production": 20}]}),
            response({"measureUnit": "Wh", "energyProducedConsumed": []}),
        ]
        api = PlenitudeApi(session, DATA["cookie"], "account", "supply", ua)
        await api.async_initialize_session()
        panel = (await api.async_fetch_panels())[0]
        assert panel["production"] == 20
        assert panel["position"] == "Request Timeout / JWE scaduto"
        await api.async_fetch_daily_production("POD", date(2026, 11, 1))
        calls = session.get.call_args_list + session.request.call_args_list
        assert len(calls) == 4
        assert all(call.kwargs["headers"]["user-agent"] == ua for call in calls)
        assert all('v="157"' in call.kwargs["headers"]["sec-ch-ua"] for call in calls)
        assert session.request.call_args_list[0].kwargs["headers"]["cookie"] == "GAESA=renewed"
        assert api.session_source_cookie == DATA["cookie"]
    asyncio.run(run())


@pytest.mark.parametrize("initialize", [True, False])
def test_406_diagnostics_do_not_expose_credentials_or_accept_rejected_cookies(initialize, caplog):
    async def run():
        session = Mock()
        rejected = response("private response body", 406, ["TS01dc4fc6=private-token; Path=/"])
        session.get.return_value = rejected
        session.request.return_value = rejected
        api = PlenitudeApi(session, DATA["cookie"], "account", "supply")
        with pytest.raises(PlenitudeSessionRejectedError):
            if initialize:
                await api.async_initialize_session()
            else:
                await api._json_request("GET", "https://example.test", "panel details")
        assert api.session_data["cookie"] == DATA["cookie"]
        assert not api.session_changed
    asyncio.run(run())
    assert "HTTP 406" in caplog.text
    assert "TS01dc4fc6" not in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("initialize", [True, False])
def test_request_timeouts_become_connection_errors(initialize):
    async def run():
        session = Mock()
        session.get.side_effect = TimeoutError
        session.request.side_effect = TimeoutError
        api = PlenitudeApi(session, "cookie", "account", "supply")
        with pytest.raises(PlenitudeApiError, match="timed out"):
            if initialize:
                await api.async_initialize_session()
            else:
                await api._json_request("GET", "https://example.test", "panel details")
    asyncio.run(run())


def test_legacy_defaults_and_header_validation():
    assert _schema()(DATA)["user_agent"] == DEFAULT_USER_AGENT
    assert _entry_data(DATA)["user_agent"] == DEFAULT_USER_AGENT
    assert _reauth_schema()({"cookie": "new"})["user_agent"] == DEFAULT_USER_AGENT
    for schema, values in ((_schema(), DATA), (_reauth_schema(), {"cookie": "new"})):
        with pytest.raises(vol.Invalid):
            schema({**values, "user_agent": "   "})
        serialized = serialize_schema(schema, custom_serializer=cv.custom_serializer)
        assert next(field for field in serialized if field["name"] == "user_agent")["type"] == "string"
    with pytest.raises(PlenitudeApiError, match="single header"):
        PlenitudeApi(None, "cookie", "account", "supply", "Chrome/156\r\nInjected: header")


def test_validation_passes_configured_identity():
    async def run():
        api = SimpleNamespace(
            async_initialize_session=AsyncMock(), async_fetch_panels=AsyncMock(),
            session_data={"cookie": "renewed"},
        )
        with (
            patch("custom_components.plenitude_panels.config_flow.async_create_clientsession") as factory,
            patch("custom_components.plenitude_panels.config_flow.PlenitudeApi", return_value=api) as client,
        ):
            assert await _validate(Mock(), {**DATA, "user_agent": "custom browser"}) == {"cookie": "renewed"}
            assert client.call_args.kwargs["user_agent"] == "custom browser"
            assert isinstance(factory.call_args.kwargs["cookie_jar"], DummyCookieJar)
            assert factory.call_args.kwargs["auto_cleanup"] is False
            factory.return_value.detach.assert_called_once_with()
    asyncio.run(run())


def assert_cookie_transport_is_isolated(jar):
    """Exercise aiohttp's actual header merging with a stale server cookie."""
    url = URL("https://eniplenitude.com/serviceDAp/api/c360/init")
    jar.update_cookies({"GAESA": "stale", "TS01dc4fc6": "rejected"}, response_url=url)
    supplied = "GAESA=fresh; GYSESSION=browser; TS01dc4fc6=browser"
    request = ClientRequest(
        "GET", url, headers={"Cookie": supplied}, cookies=jar.filter_cookies(url)
    )
    assert request.headers["Cookie"] == supplied


def test_validation_failure_releases_isolated_session():
    async def run():
        api = SimpleNamespace(
            async_initialize_session=AsyncMock(side_effect=PlenitudeSessionRejectedError),
        )
        with (
            patch("custom_components.plenitude_panels.config_flow.async_create_clientsession") as factory,
            patch("custom_components.plenitude_panels.config_flow.PlenitudeApi", return_value=api),
        ):
            with pytest.raises(PlenitudeSessionRejectedError):
                await _validate(Mock(), DATA)
            assert_cookie_transport_is_isolated(factory.call_args.kwargs["cookie_jar"])
            factory.return_value.detach.assert_called_once_with()
    asyncio.run(run())


def test_setup_uses_isolated_cookie_transport():
    async def run():
        api = SimpleNamespace(
            async_initialize_session=AsyncMock(side_effect=PlenitudeSessionRejectedError),
        )
        with (
            patch("custom_components.plenitude_panels.async_create_clientsession") as factory,
            patch("custom_components.plenitude_panels.PlenitudeApi", return_value=api) as client,
        ):
            with pytest.raises(ConfigEntryAuthFailed):
                await async_setup_entry(Mock(), SimpleNamespace(data=DATA))
            assert client.call_args.args[0] is factory.return_value
            assert_cookie_transport_is_isolated(factory.call_args.kwargs["cookie_jar"])
            assert "auto_cleanup" not in factory.call_args.kwargs
    asyncio.run(run())


@pytest.mark.parametrize("step", ["user", "settings", "reauth_confirm"])
@pytest.mark.parametrize(("error", "message"), [
    (PlenitudeSessionRejectedError(), "session_rejected"),
    (TimeoutError(), "cannot_connect"),
])
def test_failed_connection_forms_keep_submitted_identity(step, error, message):
    async def run():
        entry = SimpleNamespace(data=DATA)
        if step == "settings":
            flow = PlenitudePanelsOptionsFlow(entry)
        else:
            flow = PlenitudePanelsConfigFlow()
            flow._reauth_entry = entry
            flow._validate = AsyncMock(side_effect=error)
        flow.hass = Mock()
        submitted = {**DATA, "cookie": "fresh cookie", "user_agent": "fresh browser"}
        with patch("custom_components.plenitude_panels.config_flow._validate", side_effect=error):
            result = await getattr(flow, f"async_step_{step}")(submitted)
        assert result["errors"] == {"base": message}
        defaults = result["data_schema"]({})
        assert defaults["cookie"] == "fresh cookie"
        assert defaults["user_agent"] == "fresh browser"
    asyncio.run(run())


@pytest.mark.parametrize("step", ["settings", "reauth_confirm"])
def test_successful_connection_persists_identity_and_rotated_cookie(step):
    async def run():
        entry = SimpleNamespace(data=DATA, entry_id="entry", unique_id="account_supply")
        flow = (
            PlenitudePanelsOptionsFlow(entry) if step == "settings"
            else PlenitudePanelsConfigFlow()
        )
        flow._reauth_entry = entry
        flow.hass = Mock()
        flow.hass.config_entries.async_entries.return_value = [entry]
        flow.hass.config_entries.async_reload = AsyncMock()
        flow._validate = AsyncMock(return_value={"cookie": "renewed"})
        submitted = {**DATA, "user_agent": "custom browser"}
        with patch(
            "custom_components.plenitude_panels.config_flow._validate",
            return_value={"cookie": "renewed"},
        ):
            await getattr(flow, f"async_step_{step}")(submitted)
        saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert saved["user_agent"] == "custom browser"
        assert saved["cookie"] == "renewed"
        assert saved["account_id"] == DATA["account_id"]
        flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")
    asyncio.run(run())


@pytest.mark.parametrize("status,error,failure", [
    (302, PlenitudeApiError, None), (401, PlenitudeAuthError, TimeoutError()),
    (403, PlenitudeAuthError, None), (406, PlenitudeSessionRejectedError, ClientPayloadError()),
    (406, PlenitudeSessionRejectedError, None), (408, PlenitudeApiError, None),
    (429, PlenitudeApiError, None), (503, PlenitudeApiError, None),
])
def test_http_status_precedes_error_body(status, error, failure):
    session = Mock()
    reply = response("Request timeout", status, ["GAESA=bad"], failure=failure)
    session.get.return_value = reply
    api = PlenitudeApi(session, DATA["cookie"], "account", "supply")
    with pytest.raises(PlenitudeApiError) as caught:
        asyncio.run(api.async_initialize_session())
    assert type(caught.value) is error
    assert not api.session_changed
    reply.__aenter__.return_value.text.assert_not_awaited()
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert session.get.call_args.kwargs["timeout"].total == 30


@pytest.mark.parametrize("body,mime,failure,error", [
    ("", "application/json", None, None),
    ("OK", "text/plain", None, None),
    ('{"ready":true}', "application/json", None, None),
    ('{"label":"request timeout"}', "application/json", None, None),
    ("Jwe Scaduto", "text/plain", None, PlenitudeAuthError),
    ("JWE scaduto", "application/json", None, PlenitudeAuthError),
    ('{"error":"Request timeout","message":"JWE scaduto"}', "application/json", None, PlenitudeAuthError),
    ('{"message":"Request timeout","error":"JWE scaduto"}', "application/json", None, PlenitudeAuthError),
    ('{"label":"JWE scaduto"}', "application/json", None, None),
    ('{"label":"JWE scaduto"', "application/json", None, PlenitudeApiError),
    ('"JWE SCADUTO"', "application/json", None, PlenitudeAuthError),
    ('{"error":"JWE scaduto"}', "application/json", None, PlenitudeAuthError),
    ('{"message":"jwe scaduto"}', "application/json", None, PlenitudeAuthError),
    ("Request Timeout", "text/plain", None, PlenitudeApiError),
    ('"request timeout"', "application/json", None, PlenitudeApiError),
    ('{"error":"REQUEST TIMEOUT"}', "application/problem+json", None, PlenitudeApiError),
    ('{"message":"Request timeout"}', "text/plain", None, PlenitudeApiError),
    ("<html>Login</html>", "text/plain", None, PlenitudeApiError),
    ("{", "application/json", None, PlenitudeApiError),
    ("", "application/json", UnicodeError(), PlenitudeApiError),
    ("", "application/json", ClientPayloadError(), PlenitudeApiError),
    ("", "application/json", TimeoutError(), PlenitudeInitTimeoutError),
])
def test_init_body_boundary(body, mime, failure, error):
    session = Mock()
    session.get.return_value = response(body, cookies=["GAESA=new"], mime=mime, raw=True, failure=failure)
    api = PlenitudeApi(session, DATA["cookie"], "account", "supply")
    if error is None:
        asyncio.run(api.async_initialize_session())
        assert api.session_data["cookie"] == "GAESA=new"
    else:
        with pytest.raises(PlenitudeApiError) as caught:
            asyncio.run(api.async_initialize_session())
        assert type(caught.value) is error
        assert not api.session_changed
    session.get.return_value.__aenter__.return_value.text.assert_awaited_once()


def test_session_persistence_across_setup_and_partial_failure(caplog):
    async def run():
        with runtime(account_id="account-secret", supply_id="supply-secret") as (hass, entry, session, clock):
            session.get.return_value = response({}, cookies=["GAESA=setup-secret"])
            coordinator = await start_entry(hass, entry, session)
            assert entry.data["cookie"] == "GAESA=setup-secret"
            clock.now.return_value += timedelta(minutes=5)
            session.request.side_effect = [
                response(DETAILS, cookies=["GAESA=details-secret; Max-Age=120"]),
                response("body-secret", 503, ["GAESA=bad-secret", "name-secret=bad-secret"]),
            ]
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
            assert entry.data["cookie"] == "GAESA=details-secret"
            assert not coordinator.api.session_changed
            assert hass.config_entries.async_update_entry.call_count == 2
            assert session.get.call_count == 1 and session.request.call_count == 2
    caplog.set_level(logging.DEBUG, logger="custom_components.plenitude_panels")
    asyncio.run(run())
    assert "-secret" not in caplog.text


@pytest.mark.parametrize("newer", [False, True])
def test_session_persistence_noop_and_newer_entry_wins(newer):
    async def run():
        with runtime() as (hass, entry, session, _):
            coordinator = await start_entry(hass, entry, session)
            session.get.side_effect = [
                response({}, cookies=["GAESA=temporary"]), response({}, cookies=[DATA["cookie"]]),
            ]
            await coordinator.api.async_initialize_session()
            if newer:
                entry.data["cookie"] = "GAESA=newer"
            else:
                await coordinator.api.async_initialize_session()
            assert coordinator.async_persist_session() is None
            hass.config_entries.async_update_entry.assert_not_called()
            assert entry.data["cookie"] == ("GAESA=newer" if newer else DATA["cookie"])
            assert not coordinator.api.session_changed
    asyncio.run(run())


@pytest.mark.parametrize("endpoint,body", [
    ("details", []), ("details", {"panels": [None]}), ("production", {}),
    ("production", "invalid"), ("aggregate", []),
])
def test_invalid_container_preserves_session(endpoint, body):
    session = Mock()
    session.request.return_value = response(body, cookies=["GAESA=rejected"])
    api = PlenitudeApi(session, DATA["cookie"], "account", "supply")
    with pytest.raises(PlenitudeApiError):
        asyncio.run(api._json_request("GET", "https://example.test", endpoint))
    assert not api.session_changed
    assert session.request.call_args.kwargs["allow_redirects"] is False


def test_cookie_deletion_only_after_success():
    session = Mock()
    session.get.return_value = response({}, cookies=["GAESA=; Max-Age=0"])
    api = PlenitudeApi(session, "GAESA=old; keep=yes", "account", "supply")
    asyncio.run(api.async_initialize_session())
    assert api.session_data["cookie"] == "keep=yes"


@pytest.mark.parametrize("endpoint", ["details", "production"])
@pytest.mark.parametrize("ids", [[None], [""], ["  "], [True], [False], [0], [1.0], [[]], [{}],
                                 ["a", "a"], [1, "1"]])
def test_bad_panel_list_cannot_rotate_session(endpoint, ids):
    session = Mock()
    panels = [{"identifier": key} for key in ids]
    session.request.return_value = response({"panels": panels}, cookies=["GAESA=rejected"])
    api = PlenitudeApi(session, DATA["cookie"], "account", "supply")
    with pytest.raises(PlenitudeApiError):
        asyncio.run(api._json_request("GET", "https://example.test", endpoint))
    assert not api.session_changed
    assert api.session_data["cookie"] == DATA["cookie"]


@pytest.mark.parametrize("wire,reading", [(1, "1"), ("1", 1)])
def test_panel_join_keeps_wire_types_and_missing_readings(wire, reading):
    session = Mock()
    session.request.side_effect = [
        response({"panels": [{"identifier": key} for key in (wire, "01", "B")]}),
        response([{"identifier": reading, "instantProductionWh": 120},
                  {"identifier": "01", "instantProductionWh": 0}]),
    ]
    api = PlenitudeApi(session, DATA["cookie"], "account", "supply")
    panels = asyncio.run(api.async_fetch_panels())
    assert [p["identifier"] for p in session.request.call_args.kwargs["json"]] == [wire, "01", "B"]
    assert panels == [{"identifier": "1", "instantProductionWh": 120},
                      {"identifier": "01", "instantProductionWh": 0}, {"identifier": "B"}]


def refuse(session, endpoint):
    refused = response("Request timeout", 406, ["GAESA=unsafe-secret"])
    session.get.return_value = refused if endpoint == "init" else response({})
    session.request.side_effect = None if endpoint != "production" else [response(DETAILS), refused] * 2
    session.request.return_value = refused


@pytest.mark.parametrize("endpoint", ["init", "details", "production"])
@pytest.mark.parametrize("phase", ["validation", "setup", "scheduled"])
def test_one_406_per_cycle(endpoint, phase, caplog):
    async def run():
        with runtime() as (hass, entry, session, clock):
            if phase == "scheduled":
                coordinator = await start_entry(hass, entry, session)
                clock.now.return_value += timedelta(minutes=5)
            refuse(session, endpoint)
            if phase == "validation":
                flow = PlenitudePanelsConfigFlow()
                flow.hass = hass
                with patch("custom_components.plenitude_panels.config_flow.async_create_clientsession",
                           return_value=session):
                    result = await flow.async_step_user(DATA)
                assert result["errors"] == {"base": "session_rejected"}
                session.detach.assert_called_once()
            elif phase == "setup":
                with pytest.raises(ConfigEntryAuthFailed):
                    await async_setup_entry(hass, entry)
            else:
                with pytest.raises(UpdateFailed, match="406"):
                    await coordinator._async_update_data()
                assert coordinator._unresolved_refusals == 1
            assert session.get.call_count == 1
            assert session.request.call_count == {"init": 0, "details": 1, "production": 2}[endpoint]
            hass.config_entries.async_update_entry.assert_not_called()
            if phase == "scheduled":
                clock.now.return_value += timedelta(minutes=5)
                refuse(session, "init")
                with pytest.raises(UpdateFailed, match="406"):
                    await coordinator._async_update_data()
                assert coordinator._unresolved_refusals == 2
                assert session.get.call_count == 2
                clock.now.return_value += timedelta(minutes=5)
                session.reset_mock()
                refuse(session, "details")
                with pytest.raises(ConfigEntryAuthFailed):
                    await coordinator._async_update_data()
                assert session.get.call_count == session.request.call_count == 1
    caplog.set_level(logging.DEBUG, logger="custom_components.plenitude_panels")
    asyncio.run(run())
    assert "unsafe-secret" not in caplog.text


def test_two_init_refusals_can_recover_without_reauthentication():
    async def run():
        with runtime() as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            session.get.side_effect = [
                response({}, 406), response({}, 406), response({}), response({}, 406),
            ]
            session.request.side_effect = [response(DETAILS), response(PRODUCTION)]
            for success in (False, False, True, False):
                clock.now.return_value += timedelta(minutes=5)
                await coordinator.async_refresh()
                assert coordinator.last_update_success is success
                if not success:
                    assert isinstance(coordinator.last_exception, UpdateFailed)
            assert session.get.call_count == 4
            assert session.request.call_count == 2
            hass.config_entries.async_update_entry.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("endpoint,status,refused", [
    ("init", 401, None), ("details", 200, None), ("aggregate", 403, None),
    ("details", 401, "retry"), ("aggregate", 403, "renewal"),
])
def test_explicit_expiry_renews_only_once_during_fetch(endpoint, status, refused):
    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            clock.now.return_value += timedelta(hours=1)
            expired = response({"message": "Jwe SCADUTO"} if status == 200 else {}, status)
            if refused == "renewal":
                session.get.side_effect = [response({}), response({}, 406)]
            if endpoint == "init":
                session.get.return_value = expired
            elif endpoint == "details":
                session.request.side_effect = [expired, response({}, 406) if refused else expired]
            else:
                coordinator.recovery.state["days"]["2026-11-02"] = {"done": False}
                session.request.side_effect = [response(DETAILS), response(PRODUCTION), expired, expired]
            with pytest.raises(ConfigEntryAuthFailed):
                await coordinator._async_update_data()
            assert session.get.call_count == (1 if endpoint == "init" else 2)
            assert session.request.call_count == {"init": 0, "details": 2, "aggregate": 3 if refused else 4}[endpoint]
            assert not coordinator._unresolved_refusals
    asyncio.run(run())


@pytest.mark.parametrize("panel_due", [True, False])
@pytest.mark.parametrize("retry", ["succeeds", "timeout", "server_timeout", "socket_timeout"])
def test_heartbeat_timeout_retry_and_cache(panel_due, retry):
    async def run():
        with runtime(poll_interval=15) as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            assert coordinator.update_interval == timedelta(minutes=5)
            cached = coordinator.data
            clock.now.return_value += timedelta(minutes=15 if panel_due else 5)
            coordinator._unresolved_refusals = 2
            session.get.side_effect = (
                [response("Request timeout")] if retry == "server_timeout"
                else [ServerTimeoutError if retry == "socket_timeout" else TimeoutError,
                      response({}) if retry in ("succeeds", "socket_timeout") else TimeoutError]
            )
            session.request.side_effect = [response(DETAILS), response(PRODUCTION)]
            success = retry in ("succeeds", "socket_timeout")
            if not success and panel_due:
                with pytest.raises(UpdateFailed):
                    await coordinator._async_update_data()
            else:
                assert (await coordinator._async_update_data() is cached) == (not panel_due)
            assert session.get.call_count == (1 if retry == "server_timeout" else 2)
            assert session.request.call_count == (2 if panel_due and success else 0)
            assert coordinator._unresolved_refusals == (0 if success else 2)
    asyncio.run(run())
