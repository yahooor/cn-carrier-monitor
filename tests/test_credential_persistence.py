"""Offline regressions for authenticated polling and HA config entry reloads."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from ha_stub import ConfigEntry, FakeHass, load_integration


@pytest.mark.asyncio
async def test_telecom_password_poll_persists_rotated_session_for_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful v1 refresh persists the exact credential bundle used to query."""
    integration = load_integration()
    hass = FakeHass()
    entry = ConfigEntry(data={
        "carrier": "telecom",
        "auth_mode": "password",
        "password": "fixture-password",
        "token": "fixture-old",
        "province_code": "01",
        "city_code": "010",
    })
    coordinator = integration.CarrierDataUpdateCoordinator(hass, entry)
    rotated = {"token": "fixture-new", "province_code": "02", "city_code": "020"}
    query = AsyncMock(side_effect=[
        {"responseData": {"resultCode": "expired"}},
        {"responseData": {"resultCode": "0000", "data": {"flowInfo": {}}}},
    ])
    try:
        monkeypatch.setattr(coordinator.client, "_qry_important_data", query)
        login = AsyncMock(return_value=rotated)
        monkeypatch.setattr(coordinator.client, "async_login", login)
        await coordinator.async_request_refresh()
        assert coordinator.last_update_success
        login.assert_awaited_once()
        assert len(hass.config_entries.updated) == 1
        assert {key: entry.data[key] for key in rotated} == rotated
        assert entry.data["password"] == "fixture-password"
    finally:
        await coordinator.async_shutdown()

    restarted_hass = FakeHass()
    restarted_entry = ConfigEntry(entry.entry_id, dict(entry.data))
    client_type = type(coordinator.client)
    restart_login = AsyncMock(side_effect=AssertionError("unexpected login after reload"))
    monkeypatch.setattr(client_type, "async_login", restart_login)

    async def query_after_restart(client: Any) -> dict[str, Any]:
        assert client._token == rotated["token"]
        assert client._province_code == rotated["province_code"]
        assert client._city_code == rotated["city_code"]
        return {"responseData": {"resultCode": "0000", "data": {"flowInfo": {}}}}

    monkeypatch.setattr(client_type, "_qry_important_data", query_after_restart)
    assert await integration.async_setup_entry(restarted_hass, restarted_entry)
    try:
        restart_login.assert_not_awaited()
        assert not restarted_hass.config_entries.updated
    finally:
        await integration.async_unload_entry(restarted_hass, restarted_entry)


@pytest.mark.asyncio
async def test_old_poll_does_not_overwrite_new_entry_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh finishing during reload preserves the explicit config entry update."""
    integration = load_integration()
    hass = FakeHass()
    entry = ConfigEntry(data={
        "carrier": "mobile",
        "cookies": "fixture=initial; scope=old",
    })
    coordinator = integration.CarrierDataUpdateCoordinator(hass, entry)
    fetch_started = asyncio.Event()
    finish_fetch = asyncio.Event()

    async def fetch() -> dict[str, float]:
        fetch_started.set()
        await finish_fetch.wait()
        return {"balance": 12.5}

    monkeypatch.setattr(coordinator.client, "async_fetch", fetch)
    monkeypatch.setattr(
        coordinator.client, "export_credentials", lambda: {"cookies": "fixture=poll; scope=old"},
    )
    refresh = asyncio.create_task(coordinator.async_request_refresh())
    try:
        await asyncio.wait_for(fetch_started.wait(), timeout=2)
        updated = {**entry.data, "cookies": "fixture=explicit; scope=new"}
        hass.config_entries.async_update_entry(entry, data=updated)
        finish_fetch.set()
        await refresh
        assert coordinator.data == {"balance": 12.5}
        assert entry.data == updated
        assert len(hass.config_entries.updated) == 1
    finally:
        finish_fetch.set()
        try:
            await refresh
        finally:
            await coordinator.async_shutdown()
