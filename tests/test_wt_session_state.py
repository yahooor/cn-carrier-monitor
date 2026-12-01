"""Offline tests for WT cookie persistence and maintenance transitions."""

from __future__ import annotations

import importlib
import json
from http.cookies import SimpleCookie
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from ha_stub import (
    ConfigEntry,
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    FakeHass,
    load_integration,
)

ACCOUNT = "offline-account"
INITIAL_COOKIE = "active=old; scoped=old; implicit=old; foreign=old; deleted=old"
ROTATED_COOKIE = "active=new; scoped=old; implicit=old; foreign=old; deleted=old"


class _Response:
    """HTTP response returned directly to aiohttp's integration consumer."""

    def __init__(self, status: int, payload: dict[str, Any], cookies: str = "") -> None:
        self.status = status
        self.cookies = SimpleCookie(cookies)
        self._payload = payload

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_error: object) -> None:
        return None

    async def text(self) -> str:
        return json.dumps(self._payload)


def _stub_requests(
    session: aiohttp.ClientSession,
    monkeypatch: pytest.MonkeyPatch,
    *responses: _Response,
) -> list[str]:
    calls: list[str] = []
    replies = iter(responses)

    def request(method: str, url: str, **kwargs: Any) -> _Response:
        assert method == "POST"
        assert url.startswith("https://m.client.10010.com/servicequerybusiness/")
        assert kwargs["allow_redirects"] is False
        calls.append(kwargs["headers"]["Cookie"])
        return next(replies)

    monkeypatch.setattr(session, "request", request)
    return calls


def _wt_entry() -> ConfigEntry:
    return ConfigEntry(data={
        "carrier": "unicom", "auth_mode": "cookie", "phone": ACCOUNT,
        "cookies": INITIAL_COOKIE,
    })


async def test_wt_success_stores_only_in_scope_rotations_and_reloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = load_integration()
    hass = FakeHass()
    entry = _wt_entry()
    coordinator = integration.CarrierDataUpdateCoordinator(hass, entry)
    package = _Response(200, {"voiceSumresource": 0})
    balance = _Response(200, {"canusefeecustNew": "2"})
    package.cookies.load(
        "active=new; Domain=m.client.10010.com; Path=/servicequerybusiness/; Secure"
    )
    package.cookies.load("scoped=new; Path=/servicequerybusiness/operationservice/")
    package.cookies.load("implicit=default-path")
    package.cookies.load("foreign=new; Domain=elsewhere.invalid; Path=/")
    package.cookies.load("deleted=new; Path=/; Max-Age=0")
    package.cookies.load("unknown=new; Path=/")
    try:
        assert isinstance(coordinator.session.cookie_jar, aiohttp.DummyCookieJar)
        calls = _stub_requests(coordinator.session, monkeypatch, package, balance)
        await coordinator.async_request_refresh()
        assert calls == [INITIAL_COOKIE, ROTATED_COOKIE]
        assert entry.data["cookies"] == ROTATED_COOKIE
        assert len(hass.config_entries.updated) == 1
    finally:
        await coordinator.async_shutdown()

    restarted = integration.CarrierDataUpdateCoordinator(
        FakeHass(), ConfigEntry(entry.entry_id, dict(entry.data)),
    )
    try:
        calls = _stub_requests(
            restarted.session, monkeypatch,
            _Response(200, {"voiceSumresource": 0}), balance,
        )
        await restarted.async_config_entry_first_refresh()
        assert calls == [ROTATED_COOKIE, ROTATED_COOKIE]
        assert not restarted.hass.config_entries.updated
    finally:
        await restarted.async_shutdown()


async def test_wt_import_saves_candidate_validated_by_balance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = load_integration()
    flow_module = importlib.import_module(f"{integration.__name__}.config_flow")
    flow = flow_module.ChinaCarrierMonitorConfigFlow()
    session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    calls = _stub_requests(
        session, monkeypatch,
        _Response(200, {"voiceSumresource": 0}, "active=new; Path=/servicequerybusiness/"),
        _Response(200, {"canusefeecustNew": 0}, "active=unverified; Path=/"),
    )

    def session_factory(**kwargs: Any) -> aiohttp.ClientSession:
        assert isinstance(kwargs["cookie_jar"], aiohttp.DummyCookieJar)
        return session

    monkeypatch.setattr(flow_module, "build_connector", lambda **_kwargs: None)
    monkeypatch.setattr(flow_module.aiohttp, "ClientSession", session_factory)
    persist = AsyncMock(return_value={"type": "create_entry"})
    monkeypatch.setattr(flow, "_persist", persist)
    try:
        result = await flow.async_step_unicom_cookie({"phone": ACCOUNT, "cookies": INITIAL_COOKIE})
        assert result["type"] == "create_entry"
        assert calls == [INITIAL_COOKIE, ROTATED_COOKIE]
        persist.assert_awaited_once()
        assert persist.call_args.args[0]["cookies"] == ROTATED_COOKIE
    finally:
        await session.close()


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("endpoint", ["package", "balance"])
async def test_wt_http_unavailable_is_transient(
    monkeypatch: pytest.MonkeyPatch, status: int, endpoint: str,
) -> None:
    integration = load_integration()
    hass = FakeHass()
    entry = _wt_entry()
    coordinator = integration.CarrierDataUpdateCoordinator(hass, entry)
    error = _Response(status, {"code": "1001"}, "active=discard; Path=/")
    responses = [error] if endpoint == "package" else [_Response(200, {}), error]
    try:
        _stub_requests(coordinator.session, monkeypatch, *responses)
        with pytest.raises(ConfigEntryNotReady, match=f"HTTP {status}"):
            await coordinator.async_request_refresh()
        assert coordinator.auth_fail_streak == 0
        assert coordinator.session_state == "degraded"
        assert coordinator.last_error["category"] == (
            "rate_limit" if status == 429 else "network"
        )
        assert entry.data["cookies"] == INITIAL_COOKIE
        assert not hass.config_entries.updated
        assert not hass.tasks
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("outcome", [
    "unqualified", "balance_empty", "wrong_account", "balance_failure",
])
async def test_wt_rejected_poll_does_not_apply_cookie_updates(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    integration = load_integration()
    hass = FakeHass()
    entry = _wt_entry()
    coordinator = integration.CarrierDataUpdateCoordinator(hass, entry)
    changed = "active=discard; Path=/"
    scenarios = {
        "unqualified": [_Response(200, {"desmobile": ACCOUNT}, changed), _Response(200, {})],
        "balance_empty": [_Response(200, {"voiceSumresource": 0}, changed), _Response(200, {})],
        "wrong_account": [
            _Response(200, {"voiceSumresource": 0, "desmobile": "10100000000"}, changed),
        ],
        "balance_failure": [
            _Response(200, {"voiceSumresource": 0, "desmobile": ACCOUNT}, changed),
            _Response(503, {}),
        ],
    }
    try:
        _stub_requests(coordinator.session, monkeypatch, *scenarios[outcome])
        if outcome == "wrong_account":
            with pytest.raises(ConfigEntryAuthFailed, match="unicom_session_mismatch"):
                await coordinator.async_request_refresh()
        elif outcome == "unqualified":
            with pytest.raises(ConfigEntryNotReady):
                await coordinator.async_request_refresh()
        else:
            await coordinator.async_request_refresh()
        assert entry.data["cookies"] == INITIAL_COOKIE
        assert coordinator.client.export_credentials()["cookies"] == INITIAL_COOKIE
        assert not hass.config_entries.updated
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("had_history", [False, True])
@pytest.mark.parametrize("outcome", ["auth", "network", "rate_limit", "success"])
async def test_maintenance_clears_when_poll_outcome_changes(
    monkeypatch: pytest.MonkeyPatch, had_history: bool, outcome: str,
) -> None:
    integration = load_integration()
    errors = integration.coordinator
    hass = FakeHass()
    entry = ConfigEntry(data={"carrier": "telecom", "auth_mode": "sms"})
    coordinator = integration.CarrierDataUpdateCoordinator(hass, entry)
    results = [{"balance": 0.0, "extra": {"region": "fixture"}}] if had_history else []
    results.append(errors.CarrierMaintenanceError("maintenance fixture"))
    outcomes = {
        "auth": errors.CarrierAuthError("session expired"),
        "network": errors.CarrierError("网络错误"),
        "rate_limit": errors.CarrierAuthError("limited", "rate_limit:fixture"),
        "success": {"balance": 1.0, "extra": {}},
    }
    results.append(outcomes[outcome])
    monkeypatch.setattr(coordinator.client, "async_fetch", AsyncMock(side_effect=results))
    try:
        if had_history:
            await coordinator.async_request_refresh()
        await coordinator.async_request_refresh()
        assert coordinator.session_state == "maintenance"
        assert coordinator.data["extra"]["maintenance"] is True

        if outcome == "auth" and not had_history:
            with pytest.raises(ConfigEntryAuthFailed):
                await coordinator.async_request_refresh()
            assert coordinator.session_state == "needs_human"
        elif outcome in ("network", "rate_limit"):
            with pytest.raises(ConfigEntryNotReady):
                await coordinator.async_request_refresh()
            assert coordinator.auth_fail_streak == 0
            assert not hass.tasks
            assert coordinator.session_state == "degraded"
        else:
            await coordinator.async_request_refresh()
            if outcome == "auth":
                assert coordinator.data["balance"] == 0.0
                assert coordinator.data["extra"]["login_expired"] is True
                assert coordinator.session_state == "degraded"
            else:
                assert coordinator.session_state == "healthy"
        assert "maintenance" not in coordinator.data.get("extra", {})
        assert "maintenance_error" not in coordinator.data.get("extra", {})
        if had_history and outcome != "success":
            assert coordinator.data["extra"]["region"] == "fixture"
    finally:
        await coordinator.async_shutdown()
