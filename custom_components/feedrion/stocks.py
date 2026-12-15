"""My stocks, quoted by Home Assistant itself with the reader's OWN key.

Feedrion never relays a share price (the reader's free plan licenses personal
use, not redistribution), so the server only hands over the list of symbols.
The quote is fetched here, from this Home Assistant, straight from the
provider — the same thing the phone does. The key lives in this integration's
options and is sent to nobody but the provider.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote as url_quote

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=20)

# Requests a free key allows per day. The phone spends the same allowance and
# cannot see what Home Assistant spends, so only HALF of it is ever used here.
DAILY_LIMIT = {"twelvedata": 800, "alphavantage": 25, "eodhd": 20}


@dataclass
class Quote:
    price: float
    change_pct: float | None
    currency: str | None
    as_of: datetime | None


# What a failed quote reports, and nothing else: a provider's own message or
# a network error can carry the request (and with it the key) back.
ERROR_REFUSED = "refused"            # the key, or its plan, was refused
ERROR_QUOTA = "quota"                # the provider's allowance is spent
ERROR_UNKNOWN_SYMBOL = "unknown_symbol"
ERROR_NO_PRICE = "no_price"
ERROR_INVALID = "invalid_answer"
ERROR_UNREACHABLE = "unreachable"
ERROR_PROVIDER = "provider_error"    # anything else the provider said
ERROR_UNKNOWN_PROVIDER = "unknown_provider"
ERROR_CODES = frozenset({
    ERROR_REFUSED, ERROR_QUOTA, ERROR_UNKNOWN_SYMBOL, ERROR_NO_PRICE, ERROR_INVALID,
    ERROR_UNREACHABLE, ERROR_PROVIDER, ERROR_UNKNOWN_PROVIDER,
})


class QuoteError(Exception):
    """The provider refused (bad key, plan, unknown symbol, quota). Carries
    one of [ERROR_CODES] only, never a provider's text."""

    def __init__(self, code: str) -> None:
        self.code = code if code in ERROR_CODES else ERROR_PROVIDER
        super().__init__(self.code)


def _num(value: Any) -> float | None:
    """A finite number, or None: NaN and infinities are no price."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip().rstrip("%"))
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _when(value: Any) -> datetime | None:
    """The quote's date, or None when it does not read as one (an
    out-of-range timestamp costs the date, never the quote)."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc)
        parsed = datetime.fromisoformat(str(value))
    except (ValueError, OverflowError, OSError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _provider_message(message: Any) -> str:
    """A provider's error text, reduced to a code; the text itself is dropped."""
    text = str(message or "").lower()
    if any(word in text for word in ("limit", "credits", "frequency", "quota", "premium endpoint")):
        return ERROR_QUOTA
    if any(word in text for word in ("apikey", "api key", "api_key", "token", "unauthorized", " plan")):
        return ERROR_REFUSED
    if any(word in text for word in ("symbol", "not found", "invalid api call")):
        return ERROR_UNKNOWN_SYMBOL
    return ERROR_PROVIDER


def parse_twelvedata(body: Any) -> Quote:
    if not isinstance(body, dict):
        raise QuoteError(ERROR_INVALID)
    if body.get("status") == "error":
        raise QuoteError(ERROR_QUOTA if body.get("code") == 429 else _provider_message(body.get("message")))
    price = _num(body.get("close"))
    if price is None:
        raise QuoteError(ERROR_NO_PRICE)
    return Quote(price, _num(body.get("percent_change")), body.get("currency"),
                 _when(body.get("timestamp") or body.get("datetime")))


def parse_alphavantage(body: Any) -> Quote:
    quote = body.get("Global Quote") if isinstance(body, dict) else None
    if not isinstance(quote, dict) or not quote:
        if isinstance(body, dict) and (body.get("Note") or body.get("Information")):
            raise QuoteError(ERROR_QUOTA)
        raise QuoteError(ERROR_UNKNOWN_SYMBOL)
    price = _num(quote.get("05. price"))
    if price is None:
        raise QuoteError(ERROR_NO_PRICE)
    # A free key answers the last CLOSE: dated by its trading day, never "now".
    return Quote(price, _num(quote.get("10. change percent")), None, _when(quote.get("07. latest trading day")))


def parse_eodhd(body: Any) -> Quote:
    if isinstance(body, list) and body:
        body = body[0]
    if not isinstance(body, dict):
        raise QuoteError(ERROR_INVALID)
    # An unknown ticker is not a 404 here: every field says "NA".
    price = _num(body.get("close"))
    if price is None or price == 0:
        raise QuoteError(ERROR_UNKNOWN_SYMBOL)
    change = _num(body.get("change_p"))
    previous = _num(body.get("previousClose"))
    # A 0 % (or no figure) that the previous close contradicts is not believed.
    if previous and (change is None or (change == 0 and previous != price)):
        change = (price - previous) / previous * 100
        if not math.isfinite(change):
            change = None
    return Quote(price, change, None, _when(body.get("timestamp")))


def provider_id(stock: dict[str, Any]) -> str:
    """What the provider needs to quote a stock: its id (`GLE.PA` for EODHD,
    `AI:XPAR` for Twelve Data), never the bare ticker — `GLE` alone is quoted
    on a US exchange, i.e. another company. The ticker is the fallback for a
    stock stored without an id."""
    return str(stock.get("id") or stock.get("symbol") or "")


async def fetch_quote(session: aiohttp.ClientSession, provider: str, key: str, symbol: str) -> Quote:
    if provider == "twelvedata":
        # `SYMBOL:MIC` is Feedrion's spelling; Twelve Data takes the two apart.
        ticker, _, mic = symbol.partition(":")
        params = {"symbol": ticker, "apikey": key}
        if mic:
            params["mic_code"] = mic
        url, parse = "https://api.twelvedata.com/quote", parse_twelvedata
    elif provider == "alphavantage":
        url = "https://www.alphavantage.co/query"
        params = {"function": "GLOBAL_QUOTE", "symbol": symbol, "apikey": key}
        parse = parse_alphavantage
    elif provider == "eodhd":
        url = f"https://eodhd.com/api/real-time/{url_quote(symbol, safe='.-_')}"
        params, parse = {"api_token": key, "fmt": "json"}, parse_eodhd
    else:
        raise QuoteError(ERROR_UNKNOWN_PROVIDER)
    try:
        async with session.get(url, params=params, timeout=TIMEOUT) as resp:
            if resp.status in (401, 403):
                raise QuoteError(ERROR_REFUSED)
            if resp.status == 429:
                raise QuoteError(ERROR_QUOTA)
            try:
                body = await resp.json(content_type=None)
            except (aiohttp.ContentTypeError, ValueError):
                # « from None »: the original error names the request URL.
                raise QuoteError(ERROR_INVALID) from None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        # Never the error itself: aiohttp's message holds the URL, key included.
        raise QuoteError(ERROR_UNREACHABLE) from None
    try:
        return parse(body)
    except QuoteError:
        raise
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError):
        # A malformed answer costs this quote, not the ones after it.
        raise QuoteError(ERROR_INVALID) from None
