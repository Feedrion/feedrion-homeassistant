"""Data coordinators: Feedrion's state, the event poll, and My stocks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    FeedrionAuthError,
    FeedrionClient,
    FeedrionError,
    FeedrionPremiumRequired,
)
from .const import (
    CONF_ARTICLES,
    CONF_FEEDS,
    CONF_STOCK_INTERVAL,
    CONF_STOCK_KEY,
    CONF_STOCK_PROVIDER,
    DEFAULT_ARTICLES,
    DOMAIN,
    EVENT_ALERT,
    EVENT_NEW_ARTICLE,
    ISSUE_PREMIUM,
    STATE_INTERVAL,
    STOCK_MIN_INTERVAL,
)
from .stocks import DAILY_LIMIT, Quote, QuoteError, fetch_quote, provider_id

_LOGGER = logging.getLogger(__name__)

UPCOMING_DAYS = 31
SAVED_ITEMS = 50
ALERT_ITEMS = 20


def selected_feeds(entry: ConfigEntry) -> list[int]:
    return [int(f) for f in entry.options.get(CONF_FEEDS, []) if str(f).isdigit()]


def premium_issue_id(entry_id: str) -> str:
    return f"{ISSUE_PREMIUM}_{entry_id}"


def _premium_issue(hass: HomeAssistant, entry: ConfigEntry, missing: bool, pricing_url: str | None) -> None:
    issue_id = premium_issue_id(entry.entry_id)
    if missing:
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_PREMIUM,
            translation_placeholders={"pricing_url": pricing_url or "https://feedrion.com/pricing"},
            learn_more_url=pricing_url or "https://feedrion.com/pricing",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


@dataclass
class FeedrionData:
    state: dict[str, Any]
    articles: list[dict[str, Any]] = field(default_factory=list)
    to_watch: list[dict[str, Any]] = field(default_factory=list)
    upcoming: list[dict[str, Any]] = field(default_factory=list)
    saved: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    movies_to_watch: list[dict[str, Any]] = field(default_factory=list)
    movies_upcoming: list[dict[str, Any]] = field(default_factory=list)


class FeedrionCoordinator(DataUpdateCoordinator[FeedrionData]):
    """Everything the sensors show, in four calls every five minutes."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: FeedrionClient) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=STATE_INTERVAL)
        self.client = client
        self.premium_missing = False

    async def _async_update_data(self) -> FeedrionData:
        entry = self.config_entry
        try:
            state = await self.client.state(selected_feeds(entry))
            limit = int(entry.options.get(CONF_ARTICLES, DEFAULT_ARTICLES))
            articles = await self.client.articles("all", True, limit) if limit > 0 else []
            saved = await self.client.articles("saved", False, SAVED_ITEMS)
            tv = state.get("tv") or {}
            to_watch = await self.client.to_watch() if tv.get("enabled") else []
            upcoming = await self.client.upcoming(UPCOMING_DAYS) if tv.get("enabled") else []
            alerts = await self._alerts()
            # Films (Feedrion's « Films » extension): only when the reader
            # follows some — an API from before films sends no ``movies``.
            movies = state.get("movies") or {}
            movies_to_watch = await self.client.movies_to_watch() if movies.get("enabled") else []
            movies_upcoming = await self.client.movies_upcoming() if movies.get("enabled") else []
        except FeedrionAuthError as err:
            raise ConfigEntryAuthFailed("The Feedrion session was revoked") from err
        except FeedrionPremiumRequired as err:
            if not self.premium_missing:
                self.premium_missing = True
                _premium_issue(self.hass, entry, True, None)
            raise UpdateFailed("Feedrion Premium is required") from err
        except FeedrionError as err:
            raise UpdateFailed(str(err)) from err
        if not isinstance(state, dict):
            raise UpdateFailed("Feedrion sent an unreadable state")
        # A complete, valid cycle: Premium is back. The warning goes whoever
        # raised it (this coordinator, or the one before a reload or a
        # restart, whose flag is gone); deleting is a no-op when there is none.
        self.premium_missing = False
        _premium_issue(self.hass, entry, False, None)
        return FeedrionData(state=state, articles=articles, to_watch=to_watch, upcoming=upcoming,
                            saved=saved, alerts=alerts, movies_to_watch=movies_to_watch,
                            movies_upcoming=movies_upcoming)

    async def _alerts(self) -> list[dict[str, Any]]:
        # An API from before the alerts list answers 404: the alerts card is
        # then empty, the rest of the integration carries on.
        try:
            return await self.client.alerts(ALERT_ITEMS)
        except (FeedrionAuthError, FeedrionPremiumRequired):
            raise
        except FeedrionError as err:
            if err.status == 404:
                return []
            raise


class FeedrionEvents:
    """Turns new articles of the selected feeds, and keyword alerts, into
    Home Assistant events. The first call only learns where to start, so
    connecting (or restarting) never fires a backlog of automations."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: FeedrionClient) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.cursor: str | None = None
        self._polling = False
        self._closed = False

    def close(self) -> None:
        """The entry is unloading: an answer still on its way fires nothing."""
        self._closed = True

    async def poll(self, _now: datetime | None = None) -> None:
        # One poll at a time: a tick that comes while the previous call is
        # still waiting (a slow answer, a token rotation) is skipped, or two
        # calls would read the same cursor and fire the same events twice.
        if self._polling or self._closed:
            return
        self._polling = True
        try:
            await self._poll()
        finally:
            self._polling = False

    async def _poll(self) -> None:
        try:
            page = await self.client.events(self.cursor, selected_feeds(self.entry))
        except FeedrionAuthError:
            if not self._closed:
                self.entry.async_start_reauth(self.hass)
            return
        except FeedrionError as err:
            _LOGGER.debug("Feedrion events: %s", err)
            return
        if self._closed:
            return
        # The whole page is checked before anything is fired: a page that
        # does not read moves nothing, not even the cursor.
        events = page.get("events")
        cursor = page.get("cursor")
        if events is None:
            events = []
        if not isinstance(events, list) or not all(isinstance(e, dict) for e in events) \
                or (cursor is not None and not isinstance(cursor, str)):
            _LOGGER.debug("Feedrion events: unreadable page")
            return
        self.cursor = cursor or self.cursor
        for event in events:
            article = event.get("article")
            article = article if isinstance(article, dict) else {}
            data = {
                "config_entry_id": self.entry.entry_id,
                "article_id": article.get("id"),
                "feed_id": article.get("feed_id"),
                "feed": article.get("feed_title"),
                "title": article.get("title"),
                "masked": article.get("masked", False),
                "url": article.get("url"),
                "image_url": article.get("image_url"),
                "published_at": article.get("published_at"),
            }
            if event.get("type") == "alert":
                self.hass.bus.async_fire(EVENT_ALERT, {**data, "keyword": event.get("keyword")})
            else:
                self.hass.bus.async_fire(EVENT_NEW_ARTICLE, data)


BUDGET_STORE = f"{DOMAIN}.stock_budget"
_BUDGET_KEY = f"{DOMAIN}_stock_budget"


def key_fingerprint(provider: str, key: str) -> str:
    """Names a provider key in the shared budget without storing it."""
    return hashlib.sha256(f"feedrion-stock-budget|{provider}|{key}".encode()).hexdigest()[:24]


class StockBudget:
    """What each provider key has spent today, shared by every entry that uses
    the key and kept across restarts (Home Assistant's storage), with where
    each entry's round of symbols is up to. Holds key fingerprints only."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, 1, BUDGET_STORE)
        self._data: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    @classmethod
    def of(cls, hass: HomeAssistant) -> StockBudget:
        budget = hass.data.get(_BUDGET_KEY)
        if budget is None:
            budget = hass.data[_BUDGET_KEY] = cls(hass)
        return budget

    async def _load(self) -> dict[str, Any]:
        if self._data is None:
            loaded = await self._store.async_load()
            self._data = loaded if isinstance(loaded, dict) else {}
        return self._data

    def _record(self, data: dict[str, Any], fingerprint: str, day: str) -> dict[str, Any]:
        record = data.get(fingerprint)
        if not isinstance(record, dict) or record.get("day") != day:
            rounds = record.get("next") if isinstance(record, dict) and isinstance(record.get("next"), dict) else {}
            record = data[fingerprint] = {"day": day, "spent": 0, "next": rounds}
        return record

    async def reserve(self, fingerprint: str, day: str, limit: int) -> bool:
        """Take one request of today's [limit], BEFORE it is sent."""
        async with self._lock:
            data = await self._load()
            record = self._record(data, fingerprint, day)
            if int(record.get("spent") or 0) >= limit:
                return False
            record["spent"] = int(record.get("spent") or 0) + 1
            await self._store.async_save(data)
            return True

    async def next_index(self, fingerprint: str, day: str, entry_id: str) -> int:
        async with self._lock:
            data = await self._load()
            value = self._record(data, fingerprint, day)["next"].get(entry_id, 0)
            return value if isinstance(value, int) and value >= 0 else 0

    async def set_next_index(self, fingerprint: str, day: str, entry_id: str, index: int) -> None:
        async with self._lock:
            data = await self._load()
            self._record(data, fingerprint, day)["next"][entry_id] = index
            await self._store.async_save(data)


class StocksCoordinator(DataUpdateCoordinator[dict[str, Quote]]):
    """Quotes My stocks with the reader's own key, within half its
    daily allowance (the phone spends the other half)."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, state: FeedrionCoordinator) -> None:
        provider = entry.options.get(CONF_STOCK_PROVIDER)
        minimum = STOCK_MIN_INTERVAL.get(provider or "", 60)
        minutes = max(int(entry.options.get(CONF_STOCK_INTERVAL) or minimum), minimum)
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_stocks",
                         update_interval=timedelta(minutes=minutes))
        self.provider: str | None = provider
        self.key: str | None = entry.options.get(CONF_STOCK_KEY)
        self.state = state
        self.errors: dict[str, str] = {}
        # When each symbol was last quoted successfully.
        self.fetched_at: dict[str, datetime] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.provider and self.key)

    def symbols(self) -> list[dict[str, Any]]:
        if self.state.data is None:
            return []
        stocks = self.state.data.state.get("personal_stocks") or []
        # A symbol is written for ONE provider; another provider's id would
        # quote nothing, or the wrong company.
        return [s for s in stocks if isinstance(s, dict) and s.get("id")
                and (s.get("provider") or self.provider) == self.provider]

    def listed(self, stock_id: str) -> bool | None:
        """Whether My stocks still holds [stock_id]; None while the list is
        not known (Feedrion unreachable): unknown is not removed."""
        if self.state.data is None:
            return None
        return any(s.get("id") == stock_id for s in self.symbols())

    def stale(self, stock_id: str) -> bool:
        """No successful quote for two update intervals (or never)."""
        at = self.fetched_at.get(stock_id)
        interval = self.update_interval or timedelta(hours=1)
        return at is None or datetime.now(timezone.utc) - at > 2 * interval

    async def _async_update_data(self) -> dict[str, Quote]:
        quotes = dict(self.data or {})
        stocks = self.symbols()
        if self.state.data is not None:
            # Removed from My stocks (the list is known): its last quote and
            # error go, whatever happens to the requests below.
            current = {s["id"] for s in stocks}
            for gone in [k for k in quotes if k not in current]:
                quotes.pop(gone, None)
            for table in (self.errors, self.fetched_at):
                for gone in [k for k in table if k not in current]:
                    table.pop(gone, None)
        if not self.enabled or not stocks:
            return quotes
        provider, key = self.provider or "", self.key or ""
        budget = StockBudget.of(self.hass)
        fingerprint = key_fingerprint(provider, key)
        day = datetime.now(timezone.utc).date().isoformat()
        limit = DAILY_LIMIT.get(provider, 0) // 2
        session = async_get_clientsession(self.hass)
        # Round-robin, where the last cycle stopped: with more symbols than
        # the day allows, each still gets its turn.
        start = await budget.next_index(fingerprint, day, self.config_entry.entry_id) % len(stocks)
        done = 0
        for offset in range(len(stocks)):
            if not await budget.reserve(fingerprint, day, limit):
                break
            stock = stocks[(start + offset) % len(stocks)]
            done = offset + 1
            try:
                quotes[stock["id"]] = await fetch_quote(session, provider, key, provider_id(stock))
                self.errors.pop(stock["id"], None)
                self.fetched_at[stock["id"]] = datetime.now(timezone.utc)
            except QuoteError as err:
                # The last quote stays; what went wrong is shown beside it,
                # as a code (never the provider's text).
                self.errors[stock["id"]] = err.code
        await budget.set_next_index(fingerprint, day, self.config_entry.entry_id, (start + done) % len(stocks))
        return quotes
