"""Concurrent calls, answers that do not read, quotes and their daily budget,
the Premium warning after a reload, and the options' provider key."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import AsyncMock, Mock

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.feedrion import config_flow as cf
from custom_components.feedrion import coordinator as co
from custom_components.feedrion.api import FeedrionClient, FeedrionConnectionError, FeedrionPremiumRequired
from custom_components.feedrion.const import DOMAIN
from custom_components.feedrion.stocks import (
    QuoteError,
    fetch_quote,
    parse_alphavantage,
    parse_eodhd,
    parse_twelvedata,
)

# ── The API client ───────────────────────────────────────────────────────────


async def test_a_late_401_does_not_rotate_the_session_twice() -> None:
    api = FeedrionClient(None, "https://feedrion.example", "old", "fake-refresh")  # type: ignore[arg-type]
    rotations: list[int] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def send(method: str, path: str, *args: Any, **kwargs: Any) -> tuple[int, Any]:
        if path == "/auth/refresh":
            rotations.append(1)
            return 200, {"access_token": f"new-{len(rotations)}", "refresh_token": "next"}
        token = api.access_token
        if path.endswith("/me"):
            started.set()
            await release.wait()
        if token == "old":
            return 401, {}
        return 200, {}

    api._send = send  # type: ignore[method-assign]
    slow = asyncio.create_task(api.me())
    await started.wait()
    try:
        await api.state([])
    finally:
        release.set()
    await slow
    assert len(rotations) == 1


@pytest.mark.parametrize("body", [None, "", [], "<html>"])
async def test_a_success_that_does_not_read_is_a_connection_error(body: Any) -> None:
    api = FeedrionClient(None, "https://feedrion.example", "fake-access")  # type: ignore[arg-type]
    api._send = AsyncMock(return_value=(200, body))  # type: ignore[method-assign]
    with pytest.raises(FeedrionConnectionError):
        await api.state([])


async def test_a_write_answered_204_is_still_fine() -> None:
    api = FeedrionClient(None, "https://feedrion.example", "fake-access")  # type: ignore[arg-type]
    api._send = AsyncMock(return_value=(204, None))  # type: ignore[method-assign]
    await api.mark_read([1])


async def test_an_unreadable_state_keeps_the_last_data(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    client = AsyncMock()
    client.state.side_effect = FeedrionConnectionError(200, "invalid_response")
    coordinator = co.FeedrionCoordinator(hass, entry, client)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


# ── Events ───────────────────────────────────────────────────────────────────


async def test_two_ticks_during_a_slow_poll_fire_each_event_once() -> None:
    hass, entry = Mock(), NS(options={}, entry_id="test")
    started, release = asyncio.Event(), asyncio.Event()

    async def events(cursor: str | None, feeds: list[int]) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"cursor": "a2|m0", "events": [
            {"type": "new_article", "article": {"id": 2}}] if cursor == "a1|m0" else []}

    poller = co.FeedrionEvents(hass, entry, NS(events=events))  # type: ignore[arg-type]
    poller.cursor = "a1|m0"
    first = asyncio.create_task(poller.poll())
    await started.wait()
    second = asyncio.create_task(poller.poll())
    await asyncio.sleep(0)
    release.set()
    await first
    await second
    assert hass.bus.async_fire.call_count == 1
    # The guard is released: the next tick polls again.
    started.clear()
    await poller.poll()
    assert started.is_set()


async def test_an_answer_after_unload_fires_nothing() -> None:
    hass, entry = Mock(), NS(options={}, entry_id="test")
    release = asyncio.Event()

    async def events(cursor: str | None, feeds: list[int]) -> dict[str, Any]:
        await release.wait()
        return {"cursor": "a2|m0", "events": [{"type": "alert", "article": {"id": 2}}]}

    poller = co.FeedrionEvents(hass, entry, NS(events=events))  # type: ignore[arg-type]
    poller.cursor = "a1|m0"
    task = asyncio.create_task(poller.poll())
    await asyncio.sleep(0)
    poller.close()
    release.set()
    await task
    hass.bus.async_fire.assert_not_called()


@pytest.mark.parametrize("page", [
    {"cursor": "a2|m0", "events": "nope"},
    {"cursor": "a2|m0", "events": [1, 2]},
    {"cursor": 7, "events": []},
])
async def test_a_page_that_does_not_read_moves_nothing(page: dict[str, Any]) -> None:
    hass, entry = Mock(), NS(options={}, entry_id="test")
    poller = co.FeedrionEvents(hass, entry, NS(events=AsyncMock(return_value=page)))  # type: ignore[arg-type]
    poller.cursor = "a1|m0"
    await poller.poll()
    assert poller.cursor == "a1|m0"
    hass.bus.async_fire.assert_not_called()


# ── Quotes ───────────────────────────────────────────────────────────────────


async def test_a_network_error_never_carries_the_key() -> None:
    session = Mock()
    session.get.side_effect = aiohttp.ClientError("GET https://provider.example/?apikey=FAKE_VALUE failed")
    with pytest.raises(QuoteError) as caught:
        await fetch_quote(session, "twelvedata", "FAKE_VALUE", "TEST")
    assert "FAKE_VALUE" not in str(caught.value)
    assert caught.value.code == "unreachable"
    assert caught.value.__cause__ is None


def test_a_provider_message_becomes_a_code() -> None:
    with pytest.raises(QuoteError) as caught:
        parse_twelvedata({"status": "error", "code": 401, "message": "apikey FAKE_VALUE is invalid"})
    assert str(caught.value) == "refused"
    with pytest.raises(QuoteError) as caught:
        parse_alphavantage({"Information": "rate limit for key FAKE_VALUE"})
    assert str(caught.value) == "quota"


@pytest.mark.parametrize("price", ["nan", "inf", "-inf", "unknown", float("nan")])
def test_a_non_finite_price_is_no_price(price: Any) -> None:
    with pytest.raises(QuoteError):
        parse_twelvedata({"close": price})
    with pytest.raises(QuoteError):
        parse_eodhd({"close": price})


@pytest.mark.parametrize("timestamp", [10**30, -10**30, float("inf"), "not a date"])
def test_a_date_out_of_range_costs_the_date_not_the_quote(timestamp: Any) -> None:
    quote = parse_twelvedata({"timestamp": timestamp, "close": "10"})
    assert quote.price == 10 and quote.as_of is None


def _state(*ids: str) -> NS:
    return NS(data=co.FeedrionData(state={"personal_stocks": [{"id": i, "symbol": i} for i in ids]}))


async def test_a_removed_stock_loses_its_quote_and_error(
    hass: HomeAssistant, entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.config_entries.async_update_entry(entry, options={"stock_provider": "eodhd", "stock_api_key": "fake"})
    monkeypatch.setattr(co, "fetch_quote", AsyncMock(return_value=co.Quote(1.0, None, None, None)))
    state = _state("kept")
    stocks = co.StocksCoordinator(hass, entry, state)  # type: ignore[arg-type]
    stocks.data = {"gone": co.Quote(2.0, None, None, None)}
    stocks.errors = {"gone": "quota"}
    result = stocks.data = await stocks._async_update_data()
    assert set(result) == {"kept"}
    assert stocks.errors == {}
    assert stocks.listed("gone") is False and stocks.listed("kept") is True
    # Feedrion unreachable: the list is unknown, nothing is dropped.
    state.data = None
    assert stocks.listed("kept") is None
    assert set(await stocks._async_update_data()) == {"kept"}


@pytest.mark.parametrize("restart", [False, True])
async def test_the_daily_budget_survives_a_reload_and_every_symbol_gets_its_turn(
    hass: HomeAssistant, entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch, restart: bool,
) -> None:
    hass.config_entries.async_update_entry(entry, options={"stock_provider": "eodhd", "stock_api_key": "fake"})
    state = _state(*(str(i) for i in range(11)))
    quote = AsyncMock(return_value=co.Quote(1.0, None, None, None))
    monkeypatch.setattr(co, "fetch_quote", quote)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(co, "datetime", NS(now=lambda tz=None: now))
    stocks = co.StocksCoordinator(hass, entry, state)  # type: ignore[arg-type]
    for hour in range(24):
        if restart and hour == 12:
            stocks = co.StocksCoordinator(hass, entry, state)  # type: ignore[arg-type]
        stocks.data = await stocks._async_update_data()
        now += timedelta(hours=1)
    assert quote.await_count == 10  # half of EODHD's 20 a day
    await stocks._async_update_data()
    assert len({c.args[-1] for c in quote.await_args_list}) == 11


async def test_two_entries_with_the_same_key_share_one_budget(
    hass: HomeAssistant, entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = {"stock_provider": "eodhd", "stock_api_key": "fake"}
    hass.config_entries.async_update_entry(entry, options=options)
    other = MockConfigEntry(domain=DOMAIN, data=dict(entry.data), options=options)
    other.add_to_hass(hass)
    quote = AsyncMock(return_value=co.Quote(1.0, None, None, None))
    monkeypatch.setattr(co, "fetch_quote", quote)
    state = _state(*(str(i) for i in range(8)))
    for e in (entry, other):
        await co.StocksCoordinator(hass, e, state)._async_update_data()  # type: ignore[arg-type]
    assert quote.await_count == 10


# ── The Premium warning ──────────────────────────────────────────────────────


async def test_the_premium_warning_goes_once_premium_is_back_after_a_reload(
    hass: HomeAssistant, entry: MockConfigEntry,
) -> None:
    client = AsyncMock()
    client.state.side_effect = FeedrionPremiumRequired(402)
    first = co.FeedrionCoordinator(hass, entry, client)
    with pytest.raises(UpdateFailed):
        await first._async_update_data()
    registry = ir.async_get(hass)
    key = co.premium_issue_id(entry.entry_id)
    assert registry.async_get_issue(DOMAIN, key) is not None
    # A transient error keeps the warning.
    client.state.side_effect = FeedrionConnectionError(503)
    with pytest.raises(UpdateFailed):
        await co.FeedrionCoordinator(hass, entry, client)._async_update_data()
    assert registry.async_get_issue(DOMAIN, key) is not None
    client.state.side_effect = None
    client.state.return_value = {}
    client.articles.return_value = []
    client.alerts.return_value = []
    await co.FeedrionCoordinator(hass, entry, client)._async_update_data()
    assert registry.async_get_issue(DOMAIN, key) is None


# ── Options: the provider's key ──────────────────────────────────────────────


def _options_flow(previous: dict[str, Any]) -> NS:
    client = NS(catalog=AsyncMock(return_value={}))
    entry = NS(options=previous, runtime_data=NS(client=client))
    return NS(config_entry=entry, async_show_form=lambda **kw: kw, async_create_entry=lambda **kw: kw)


async def test_a_key_does_not_follow_a_change_of_provider() -> None:
    previous = {"stock_provider": "eodhd", "stock_api_key": "fake_A"}
    flow = _options_flow(previous)
    for key in ("fake_A", None):
        given = {**previous, "stock_provider": "twelvedata", "stock_api_key": key}
        result = await cf.FeedrionOptionsFlow.async_step_init(flow, given)  # type: ignore[arg-type]
        assert result.get("errors", {}).get("stock_api_key") == "key_required"
    result = await cf.FeedrionOptionsFlow.async_step_init(  # type: ignore[arg-type]
        flow, {"stock_provider": "twelvedata", "stock_api_key": "fake_B"})
    assert result["data"]["stock_api_key"] == "fake_B"


async def test_an_empty_key_keeps_the_same_provider_s_key_and_no_provider_drops_it() -> None:
    previous = {"stock_provider": "eodhd", "stock_api_key": "fake_A"}
    flow = _options_flow(previous)
    kept = await cf.FeedrionOptionsFlow.async_step_init(flow, {"stock_provider": "eodhd"})  # type: ignore[arg-type]
    assert kept["data"]["stock_api_key"] == "fake_A"
    dropped = await cf.FeedrionOptionsFlow.async_step_init(  # type: ignore[arg-type]
        flow, {"stock_api_key": "fake_A"})
    assert "stock_api_key" not in dropped["data"]
    form = await cf.FeedrionOptionsFlow.async_step_init(flow, None)  # type: ignore[arg-type]
    key_field = next(k for k in form["data_schema"].schema if str(k) == "stock_api_key")
    assert not (key_field.description or {}).get("suggested_value")
