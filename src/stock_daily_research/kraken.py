"""Independent, public USD spot OHLC fallback with completed daily bars only.

Official contract: https://docs.kraken.com/api-reference/market-data/get-ohlc-data
The endpoint retains 720 completed rows plus an uncommitted final row. It cannot
page older history, so this source never splices rows from another exchange.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta, timezone
from threading import Lock

import pandas as pd
import requests

from .models import TickerConfig, ValuationSnapshot

KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"
KRAKEN_CRYPTO_PRICE_SOURCE = "Kraken 公開現貨日 K 線（加密資產價格備援）"
KRAKEN_CRYPTO_PRODUCTS = {
    "BTC-USD": ("XBTUSD", "XXBTZUSD"),
    "ETH-USD": ("ETHUSD", "XETHZUSD"),
}
KRAKEN_TIMEOUT = 10
_REQUEST_LOCK = Lock()


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _fetch_payload(pair: str) -> object:
    for attempt in range(2):
        try:
            # There are only two supported pairs. Serialize their bounded
            # public requests rather than sending a report-wide burst.
            with _REQUEST_LOCK:
                response = requests.get(
                    KRAKEN_OHLC_URL, params={"pair": pair, "interval": 1440},
                    headers={"User-Agent": "StockDailyResearch/1.0 (personal research)"},
                    timeout=KRAKEN_TIMEOUT,
                )
            try:
                response.raise_for_status()
                return response.json()
            finally:
                response.close()
        except requests.RequestException as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            transient = (
                not isinstance(error, requests.exceptions.SSLError)
                and (isinstance(error, (requests.Timeout, requests.ConnectionError))
                     or status == 429 or (status is not None and status >= 500))
            )
            if attempt or not transient:
                raise
            time.sleep(0.5)
    raise RuntimeError("Kraken OHLC request failed")


def _completed_history(payload: object, expected_pair: str, report_date: date, retrieved_at: datetime) -> pd.DataFrame:
    if not isinstance(payload, dict) or payload.get("error") != []:
        raise ValueError("Kraken OHLC returned an error or unexpected response")
    result = payload.get("result")
    if not isinstance(result, dict) or set(result) - {"last"} != {expected_pair}:
        raise ValueError("Kraken OHLC response pair does not match the requested spot pair")
    rows = result.get(expected_pair)
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError("Kraken OHLC has no usable completed daily history")
    records = {}
    # The live endpoint supplies 721 rows (720 completed + current), despite
    # the docs describing a 720-entry limit. Bound the usable history itself.
    for row in rows[:-1][-720:]:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        stamp, opened, high, low, close, volume = (_number(row[i]) for i in (0, 1, 2, 3, 4, 6))
        if (stamp is None or stamp <= 0 or stamp % 86400 != 0
                or any(value is None or value <= 0 for value in (opened, high, low, close))
                or volume is None or volume < 0
                or high < max(opened, close, low) or low > min(opened, close, high)):
            continue
        if stamp + 86400 > retrieved_at.timestamp():
            continue
        try:
            when = datetime.fromtimestamp(stamp, timezone.utc)
        except (ValueError, OSError, OverflowError):
            continue
        if when.date() > report_date:
            continue
        record = {"Date": when, "Open": opened, "High": high, "Low": low, "Close": close, "Volume": volume}
        if when in records and records[when] != record:
            raise ValueError("Kraken OHLC contains conflicting daily observations")
        records[when] = record
    if not records:
        raise ValueError("Kraken OHLC has no usable completed daily history")
    return pd.DataFrame.from_records(list(records.values())).set_index("Date").sort_index()


def fetch_kraken_crypto_price_valuation(ticker: TickerConfig, *, as_of: date | None = None) -> ValuationSnapshot:
    if ticker.market != "crypto":
        raise ValueError("Kraken fallback supports crypto tickers only")
    product = KRAKEN_CRYPTO_PRODUCTS.get(ticker.symbol.upper())
    if product is None or ticker.currency != "USD":
        raise ValueError("Kraken fallback supports configured BTC-USD and ETH-USD spot pairs only")
    retrieved_at = datetime.now(timezone.utc)
    requested_end = as_of or retrieved_at.date()
    history = _completed_history(_fetch_payload(product[0]), product[1], requested_end, retrieved_at)
    # Import lazily: runner and other valuation providers can share the pure
    # normalizers without introducing a module initialization cycle.
    from .valuation import (
        empty_analyst_target_metrics, empty_estimate_metrics,
        normalize_yfinance_metrics, technical_indicators_from_history,
    )
    metrics = normalize_yfinance_metrics({})
    metrics.update(empty_analyst_target_metrics())
    metrics.update(empty_estimate_metrics())
    metrics.update(technical_indicators_from_history(history))
    metrics["last_close"] = float(history["Close"].iloc[-1])
    metrics["previous_close"] = float(history["Close"].iloc[-2]) if len(history) >= 2 else None
    recent = history.loc[history.index.date > requested_end - timedelta(weeks=52)]
    metrics["fifty_two_week_high"] = float(recent["High"].max()) if not recent.empty else None
    metrics["fifty_two_week_low"] = float(recent["Low"].min()) if not recent.empty else None
    return ValuationSnapshot(
        ticker=ticker.symbol, as_of_date=history.index[-1].date(),
        source=KRAKEN_CRYPTO_PRICE_SOURCE, metrics=metrics, retrieved_at=retrieved_at,
    )
