"""Daily US price observations for the 10MA reduction reference.

The provider payload keeps Yahoo's split-adjusted Close separate from its
dividend-adjusted Adj Close. Nasdaq is a second observation, not a substitute
for missing OHLC fields. No source response is treated as verified merely
because HTTP succeeded.
"""
from __future__ import annotations

import math
import os
import random
import time
from datetime import date, datetime, time as day_time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from .market_sessions import is_market_session, market_calendar_known

_NEW_YORK = ZoneInfo("America/New_York")
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
_TIMEOUT = 10


class Sma10SourceError(ValueError):
    """An expected provider, capability or data-quality failure."""


def _request_json(url: str, params: dict[str, object], *, max_retries: int = 2) -> dict[str, Any]:
    for attempt in range(max_retries + 1):
        try:
            response = requests.get(url, params=params, headers=_HEADERS, timeout=_TIMEOUT)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < max_retries:
                    time.sleep(0.25 * (2 ** attempt) + random.uniform(0, 0.1))
                    continue
                raise Sma10SourceError("RATE_LIMIT" if response.status_code == 429 else "SERVER_ERROR")
            if 400 <= response.status_code < 500:
                raise Sma10SourceError(f"HTTP_{response.status_code}")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise Sma10SourceError("INVALID_RESPONSE")
            return payload
        except (requests.Timeout, requests.ConnectionError):
            if attempt == max_retries:
                raise Sma10SourceError("NETWORK_UNAVAILABLE") from None
            time.sleep(0.25 * (2 ** attempt) + random.uniform(0, 0.1))
        except Sma10SourceError:
            raise
        except (requests.HTTPError, ValueError):
            # In particular, never surface a URL containing an optional API key.
            raise Sma10SourceError("HTTP_OR_JSON_ERROR") from None
    raise Sma10SourceError("NETWORK_UNAVAILABLE")


def _number(value: Any, *, nonnegative: bool = False) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace("$", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None
    if not math.isfinite(number) or (number < 0 if nonnegative else number <= 0):
        return None
    return number


def _normalize_rows(rows: list[dict[str, Any]], target: date, *, valid_from: date | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    dates: set[date] = set()
    for row in rows:
        try:
            day = date.fromisoformat(str(row["date"]))
        except (KeyError, ValueError):
            raise Sma10SourceError("INVALID_DATE") from None
        if day > target or (valid_from is not None and day < valid_from):
            continue
        if not market_calendar_known("us", day.year):
            # Older, unverifiable years cannot contribute to the streak. Keep
            # the known-year portion and report its origin as a lower bound.
            if day.year < target.year and market_calendar_known("us", target.year):
                continue
            raise Sma10SourceError("CALENDAR_UNAVAILABLE")
        if not is_market_session(day, "us"):
            raise Sma10SourceError("NON_SESSION_BAR")
        if day in dates:
            raise Sma10SourceError("DUPLICATE_DATE")
        dates.add(day)
        close = _number(row.get("close"))
        if close is None:
            # Missing close is an actual gap, not a zero or a synthetic bar.
            continue
        opening, high, low = (_number(row.get(key)) for key in ("open", "high", "low"))
        volume = _number(row.get("volume"), nonnegative=True)
        if all(value is not None for value in (opening, high, low)):
            if high < max(opening, low, close) or low > min(opening, high, close):
                raise Sma10SourceError("INVALID_OHLC")
        result.append({"date": day.isoformat(), "open": opening, "high": high,
                       "low": low, "close": close, "volume": volume})
    return sorted(result, key=lambda row: row["date"])


def fetch_yahoo(symbol: str, target: date, *, valid_from: date | None = None) -> dict[str, Any]:
    start = datetime.combine(target - timedelta(days=230), day_time.min, _NEW_YORK)
    end = datetime.combine(target + timedelta(days=1), day_time.min, _NEW_YORK)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    payload = _request_json(url, {"period1": int(start.timestamp()), "period2": int(end.timestamp()),
                                  "interval": "1d", "events": "div,splits"})
    chart = payload.get("chart") or {}
    items = chart.get("result") or []
    if not items or not isinstance(items[0], dict):
        raise Sma10SourceError("EMPTY_RESPONSE")
    item = items[0]
    meta = item.get("meta") or {}
    if str(meta.get("symbol", "")).upper() != symbol or meta.get("currency") != "USD":
        raise Sma10SourceError("IDENTITY_UNVERIFIED")
    if meta.get("instrumentType") not in (None, "EQUITY"):
        raise Sma10SourceError("IDENTITY_UNVERIFIED")
    if symbol == "SPCX" and "space exploration technologies" not in str(meta.get("longName") or meta.get("shortName") or "").lower():
        raise Sma10SourceError("IDENTITY_UNVERIFIED")
    quote_items = (item.get("indicators") or {}).get("quote") or []
    if not quote_items:
        raise Sma10SourceError("EMPTY_RESPONSE")
    quote = quote_items[0]
    timestamps = item.get("timestamp") or []
    def at(key: str, index: int) -> Any:
        values = quote.get(key) or []
        return values[index] if index < len(values) else None
    rows = [{"date": datetime.fromtimestamp(stamp, _NEW_YORK).date().isoformat(),
             **{key: at(key, i) for key in ("open", "high", "low", "close", "volume")}}
            for i, stamp in enumerate(timestamps)]
    bars = _normalize_rows(rows, target, valid_from=valid_from)
    splits: list[dict[str, Any]] = []
    for event in ((item.get("events") or {}).get("splits") or {}).values():
        try:
            day = datetime.fromtimestamp(int(event["date"]), _NEW_YORK).date()
            numerator, denominator = float(event["numerator"]), float(event["denominator"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise Sma10SourceError("CORPORATE_ACTION_UNRESOLVED") from None
        if numerator <= 0 or denominator <= 0 or not math.isfinite(numerator / denominator):
            raise Sma10SourceError("CORPORATE_ACTION_UNRESOLVED")
        if day <= target:
            splits.append({"date": day.isoformat(), "numerator": numerator, "denominator": denominator})
    return {"source": "yahoo", "source_reference": url, "basis": "SPLIT_ADJUSTED",
            "identity_verified": True, "corporate_actions_known": True,
            "bars": bars, "splits": splits}


def fetch_nasdaq(symbol: str, target: date, *, valid_from: date | None = None) -> dict[str, Any]:
    url = f"https://api.nasdaq.com/api/quote/{symbol}/historical"
    payload = _request_json(url, {"assetclass": "stocks", "fromdate": (target - timedelta(days=230)).isoformat(),
                                  "todate": target.isoformat(), "limit": 250})
    rows = (((payload.get("data") or {}).get("tradesTable") or {}).get("rows") or [])
    normalized = []
    for row in rows:
        try:
            day = datetime.strptime(str(row.get("date")), "%m/%d/%Y").date()
        except (ValueError, TypeError):
            raise Sma10SourceError("INVALID_DATE") from None
        normalized.append({"date": day.isoformat(), **{key: row.get(key) for key in ("open", "high", "low", "close", "volume")}})
    return {"source": "nasdaq", "source_reference": url, "basis": "UNKNOWN",
            "identity_verified": False, "corporate_actions_known": False,
            "bars": _normalize_rows(normalized, target, valid_from=valid_from), "splits": []}


def fetch_alpha_vantage(symbol: str, target: date, *, valid_from: date | None = None,
                        require_splits: bool = False) -> dict[str, Any]:
    key = os.getenv("ALPHA_VANTAGE_API_KEY", "").strip()
    if not key:
        raise Sma10SourceError("API_KEY_MISSING")
    url = "https://www.alphavantage.co/query"
    payload = _request_json(url, {"function": "TIME_SERIES_DAILY", "symbol": symbol,
                                  "outputsize": "compact", "apikey": key}, max_retries=0)
    series = payload.get("Time Series (Daily)")
    meta = payload.get("Meta Data") or {}
    if not isinstance(series, dict):
        raise Sma10SourceError("QUOTA_OR_CAPABILITY")
    if str(meta.get("2. Symbol", "")).upper() != symbol:
        raise Sma10SourceError("IDENTITY_UNVERIFIED")
    rows = [{"date": day, "open": value.get("1. open"), "high": value.get("2. high"),
             "low": value.get("3. low"), "close": value.get("4. close"), "volume": value.get("5. volume")}
            for day, value in series.items() if isinstance(value, dict)]
    splits: list[dict[str, Any]] = []
    actions_known = False
    if require_splits:
        try:
            action = _request_json(url, {"function": "SPLITS", "symbol": symbol, "apikey": key}, max_retries=0)
            if str(action.get("symbol", "")).upper() != symbol or not isinstance(action.get("data"), list):
                raise Sma10SourceError("CORPORATE_ACTION_UNRESOLVED")
            for event in action["data"]:
                day = date.fromisoformat(str(event["effective_date"]))
                ratio = float(event["split_factor"])
                if not math.isfinite(ratio) or ratio <= 0:
                    raise Sma10SourceError("CORPORATE_ACTION_UNRESOLVED")
                if day <= target:
                    splits.append({"date": day.isoformat(), "numerator": ratio, "denominator": 1.0})
            actions_known = True
        except (Sma10SourceError, KeyError, TypeError, ValueError):
            # Keep the price as a provisional observation, never as verified.
            actions_known = False
    return {"source": "alpha_vantage", "source_reference": url, "basis": "RAW",
            "identity_verified": True, "corporate_actions_known": actions_known,
            "request_count": 2 if require_splits else 1,
            "bars": _normalize_rows(rows, target, valid_from=valid_from), "splits": splits}
