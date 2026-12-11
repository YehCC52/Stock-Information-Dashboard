from __future__ import annotations

import math
import re
import calendar
from numbers import Real
from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager
from threading import Lock
from time import monotonic, sleep
from typing import Any

import pandas as pd
import requests
import yfinance as yf

from .market_sessions import PRICE_BREAK_PCT
from .models import EarningsDate, TickerConfig, ValuationSnapshot
from .period_contract import (
    NASDAQ_REPORTED_MAX_AGE_MONTHS, NASDAQ_REPORTED_PERIODS, PERIOD_SCHEMA_VERSION,
    reported_quarter_is_current, sanitize_period_metrics,
)
from .market_sessions import last_completed_daily_date

# Explicit bound on yfinance price-history calls. yfinance defaults to 10s
# internally; pin it here so the timeout is visible and tunable in one place.
YF_HISTORY_TIMEOUT = 10
# Yahoo Finance is an unofficial, rate-limited source. The daily runner has
# several concurrent provider paths, so serialize its request groups across the
# process and leave a small gap between them. This favors a complete delayed
# report over a fast run that loses every market (including crypto) to 429s.
YF_MIN_REQUEST_INTERVAL_SECONDS = 0.75
_YF_REQUEST_LOCK = Lock()
_yf_last_request_at = 0.0
# Nasdaq's public quote-history endpoint is only a price-history fallback for
# US listings.  It deliberately does not replace Yahoo's fundamentals or
# earnings coverage, and remains bounded/serialized like the Yahoo calls.
NASDAQ_HISTORY_URL = "https://api.nasdaq.com/api/quote/{symbol}/historical"
NASDAQ_SUMMARY_URL = "https://api.nasdaq.com/api/quote/{symbol}/summary"
NASDAQ_EPS_URL = "https://api.nasdaq.com/api/quote/{symbol}/eps"
NASDAQ_EARNINGS_DATE_URL = "https://api.nasdaq.com/api/analyst/{symbol}/earnings-date"
NASDAQ_HISTORY_TIMEOUT = 10
NASDAQ_MIN_REQUEST_INTERVAL_SECONDS = 0.25
NASDAQ_HISTORY_LIMIT = 5000
NASDAQ_US_PRICE_SOURCE = "Nasdaq 公開歷史日線（美股價格備援）"
NASDAQ_US_FUNDAMENTALS_SOURCE = "Nasdaq 公開摘要與 EPS（美股基本面備援）"
NASDAQ_EARNINGS_SCHEDULED_SOURCE = "Nasdaq/Zacks 公開財報日曆（已排程）"
NASDAQ_EARNINGS_ESTIMATED_SOURCE = "Nasdaq/Zacks 公開財報日曆（預估）"


class EarningsCalendarUnavailable(ValueError):
    """The provider explicitly has no next schedule; not a parsing failure."""

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_CHART_TIMEOUT = 10
YAHOO_CHART_PRICE_SOURCE = "Yahoo Finance Chart 公開日線（價格與技術備援）"
COINBASE_EXCHANGE_CANDLES_URL = "https://api.exchange.coinbase.com/products/{product_id}/candles"
COINBASE_CRYPTO_PRODUCTS = {"BTC-USD": "BTC-USD", "ETH-USD": "ETH-USD"}
COINBASE_TIMEOUT = 10
COINBASE_MIN_REQUEST_INTERVAL_SECONDS = 1.0
COINBASE_CRYPTO_PRICE_SOURCE = "Coinbase Exchange 公開日 K 線（加密資產價格備援）"
_NASDAQ_HISTORY_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "User-Agent": "Mozilla/5.0 (compatible; StockDailyResearch/1.0)",
}
_NASDAQ_REQUEST_LOCK = Lock()
_nasdaq_last_request_at = 0.0
_COINBASE_REQUEST_LOCK = Lock()
_coinbase_last_request_at = 0.0
TECHNICAL_HISTORY_VERSION = 5
TECHNICAL_HISTORY_PERIOD = "2y"
MOVING_AVERAGE_PERIODS = (5, 10, 20, 60, 120, 200, 240)



YFINANCE_FIELD_MAP = {
    "last_close": "regularMarketPrice",
    "previous_close": "regularMarketPreviousClose",
    "fifty_two_week_high": "fiftyTwoWeekHigh",
    "fifty_two_week_low": "fiftyTwoWeekLow",
    "market_cap": "marketCap",
    "enterprise_value": "enterpriseValue",
    "trailing_pe": "trailingPE",
    "forward_pe": "forwardPE",
    "ttm_eps": "trailingEps",
    "forward_eps": "forwardEps",
    "analyst_target_low": "targetLowPrice",
    "analyst_target_mean": "targetMeanPrice",
    "analyst_target_median": "targetMedianPrice",
    "analyst_target_high": "targetHighPrice",
    "analyst_opinion_count": "numberOfAnalystOpinions",
    "peg_ratio": "trailingPegRatio",
    "price_to_sales": "priceToSalesTrailing12Months",
    "price_to_book": "priceToBook",
    "ev_to_revenue": "enterpriseToRevenue",
    "ev_to_ebitda": "enterpriseToEbitda",
    "sector": "sector",
    "industry": "industry",
}


@contextmanager
def yfinance_request_gate():
    """Serialize Yahoo request groups to avoid burst rate limiting."""
    global _yf_last_request_at
    with _YF_REQUEST_LOCK:
        delay = YF_MIN_REQUEST_INTERVAL_SECONDS - (monotonic() - _yf_last_request_at)
        if delay > 0:
            sleep(delay)
        try:
            yield
        finally:
            _yf_last_request_at = monotonic()


def fetch_yfinance_valuation(ticker: TickerConfig) -> ValuationSnapshot:
    """Fetch one valuation snapshot without bursting Yahoo Finance."""
    with yfinance_request_gate():
        return _fetch_yfinance_valuation(ticker)


@contextmanager
def nasdaq_history_request_gate():
    """Pace starts to the public Nasdaq fallback without serializing downloads."""
    global _nasdaq_last_request_at
    with _NASDAQ_REQUEST_LOCK:
        delay = NASDAQ_MIN_REQUEST_INTERVAL_SECONDS - (monotonic() - _nasdaq_last_request_at)
        if delay > 0:
            sleep(delay)
        _nasdaq_last_request_at = monotonic()
    yield


@contextmanager
def coinbase_request_gate():
    """Pace public Coinbase requests so two crypto assets do not burst together."""
    global _coinbase_last_request_at
    with _COINBASE_REQUEST_LOCK:
        delay = COINBASE_MIN_REQUEST_INTERVAL_SECONDS - (monotonic() - _coinbase_last_request_at)
        if delay > 0:
            sleep(delay)
        _coinbase_last_request_at = monotonic()
    yield


def completed_daily_history(history: Any, market: str, instant: datetime):
    if history is None or history.empty:
        return history
    if "Close" in history.columns:
        closes = pd.to_numeric(history["Close"], errors="coerce")
        history = history.loc[closes.map(lambda value: math.isfinite(value) and value > 0)]
    dates = history.index
    if getattr(dates, "tz", None) is not None:
        zone = "UTC" if market == "crypto" else "America/New_York" if market == "us" else "Asia/Taipei"
        dates = dates.tz_convert(zone)
    return history.loc[dates.date <= last_completed_daily_date(market, instant)]


def fetch_nasdaq_us_price_valuation(
    ticker: TickerConfig,
    *,
    as_of: date | None = None,
) -> ValuationSnapshot:
    """Fetch two years of US daily prices from Nasdaq's public history endpoint.

    This is a narrowly-scoped fallback for a Yahoo outage: it supplies daily
    OHLCV-derived price and technical metrics only.  Fundamentals, analyst
    estimates, and earnings intentionally remain unavailable rather than being
    copied from an old Yahoo snapshot.  ``as_of`` makes historical report runs
    point-in-time safe.
    """
    if ticker.market != "us":
        raise ValueError("Nasdaq public history fallback supports US tickers only")

    retrieved_at = datetime.now(timezone.utc)
    requested_end = min(as_of or retrieved_at.date(), last_completed_daily_date(ticker.market, retrieved_at))
    requested_start = requested_end - timedelta(days=730)
    params = {
        "assetclass": "stocks",
        "fromdate": requested_start.isoformat(),
        "todate": requested_end.isoformat(),
        "limit": NASDAQ_HISTORY_LIMIT,
    }
    with nasdaq_history_request_gate():
        response = requests.get(
            NASDAQ_HISTORY_URL.format(symbol=ticker.symbol),
            params=params,
            headers=_NASDAQ_HISTORY_HEADERS,
            timeout=NASDAQ_HISTORY_TIMEOUT,
        )
    response.raise_for_status()

    try:
        rows = response.json()["data"]["tradesTable"]["rows"]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Nasdaq public history returned an unexpected response") from exc
    history = _nasdaq_history_to_frame(rows)
    # Respect the requested cutoff even if the endpoint ignores its date filter.
    if not history.empty:
        history = history.loc[history.index.date <= requested_end]
    if history.empty:
        raise ValueError(f"Nasdaq public history returned no usable daily prices for {ticker.symbol}")

    technical = technical_indicators_from_history(history)
    closes = [_finite_float(value) for value in history["Close"].tolist()]
    valid_closes = [value for value in closes if value is not None and value > 0]
    if not valid_closes:
        raise ValueError(f"Nasdaq public history returned no usable close for {ticker.symbol}")

    metrics = normalize_yfinance_metrics({})
    metrics.update(empty_analyst_target_metrics())
    metrics.update(empty_estimate_metrics())
    metrics.update(technical)
    metrics["last_close"] = valid_closes[-1]
    metrics["previous_close"] = valid_closes[-2] if len(valid_closes) >= 2 else None
    recent = history.loc[history.index.date > requested_end - timedelta(weeks=52)]
    highs = [_finite_float(value) for value in recent["High"].tolist()]
    lows = [_finite_float(value) for value in recent["Low"].tolist()]
    valid_highs = [value for value in highs if value is not None and value > 0]
    valid_lows = [value for value in lows if value is not None and value > 0]
    metrics["fifty_two_week_high"] = max(valid_highs) if valid_highs else None
    metrics["fifty_two_week_low"] = min(valid_lows) if valid_lows else None

    latest_index = history.index[-1]
    latest_date = latest_index.date() if hasattr(latest_index, "date") else requested_end
    return ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=latest_date,
        source=NASDAQ_US_PRICE_SOURCE,
        metrics=metrics,
        retrieved_at=retrieved_at,
    )


def fetch_yahoo_chart_price_valuation(
    ticker: TickerConfig,
    *,
    as_of: date | None = None,
) -> ValuationSnapshot:
    """Fetch adjusted OHLCV directly from Yahoo's public chart endpoint.

    This path is intentionally independent from ``quoteSummary`` and the
    yfinance object's metadata calls.  A temporary metadata/crumb outage must
    not erase prices and technical indicators when the chart endpoint is still
    healthy.  It supplies no fundamentals or analyst estimates; those remain
    unavailable until a suitable provider or dated cache is available.
    """
    retrieved_at = datetime.now(timezone.utc)
    requested_end = min(as_of or retrieved_at.date(), last_completed_daily_date(ticker.market, retrieved_at))
    period1 = datetime.combine(
        requested_end - timedelta(days=800),
        datetime.min.time(),
        tzinfo=timezone.utc,
    )
    period2 = datetime.combine(
        requested_end + timedelta(days=1),
        datetime.min.time(),
        tzinfo=timezone.utc,
    )
    params = {
        "period1": int(period1.timestamp()),
        "period2": int(period2.timestamp()),
        "interval": "1d",
        "events": "div,splits",
        "includeAdjustedClose": "true",
    }
    with yfinance_request_gate():
        response = requests.get(
            YAHOO_CHART_URL.format(symbol=ticker.symbol),
            params=params,
            headers=_NASDAQ_HISTORY_HEADERS,
            timeout=YAHOO_CHART_TIMEOUT,
        )
    response.raise_for_status()
    try:
        result = response.json()["chart"]["result"][0]
        timestamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
        adjusted = result["indicators"].get("adjclose", [{}])[0].get("adjclose", [])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Yahoo chart returned an unexpected response") from exc

    history = _yahoo_chart_to_frame(timestamps, quote, adjusted)
    if history.empty:
        raise ValueError(f"Yahoo chart returned no usable daily prices for {ticker.symbol}")
    history = history[history.index.date <= requested_end]
    if history.empty:
        raise ValueError(f"Yahoo chart returned no rows on or before {requested_end.isoformat()}")

    technical = technical_indicators_from_history(history)
    # Display actual traded closes, retaining adjusted OHLC only for technicals.
    # In particular, never promote metadata/extended-hours quotes to a close
    # when the daily row is missing or the session is still open.
    traded = _yahoo_chart_to_frame(timestamps, quote, [])
    traded = traded.loc[traded.index.isin(history.index)]
    closes = [_finite_float(value) for value in traded["Close"].tolist()]
    valid_closes = [value for value in closes if value is not None and value > 0]
    if not valid_closes:
        raise ValueError(f"Yahoo chart returned no usable close for {ticker.symbol}")

    metrics = normalize_yfinance_metrics({})
    metrics.update(empty_analyst_target_metrics())
    metrics.update(empty_estimate_metrics())
    metrics.update(technical)
    metrics["last_close"] = valid_closes[-1]
    metrics["previous_close"] = valid_closes[-2] if len(valid_closes) >= 2 else None
    metrics["price_basis"] = "completed_daily_close"
    recent = traded.tail(252)
    highs = [_finite_float(value) for value in recent["High"].tolist()]
    lows = [_finite_float(value) for value in recent["Low"].tolist()]
    valid_highs = [value for value in highs if value is not None and value > 0]
    valid_lows = [value for value in lows if value is not None and value > 0]
    metrics["fifty_two_week_high"] = max(valid_highs) if valid_highs else None
    metrics["fifty_two_week_low"] = min(valid_lows) if valid_lows else None

    latest_index = history.index[-1]
    latest_date = latest_index.date() if hasattr(latest_index, "date") else requested_end
    return ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=latest_date,
        source=YAHOO_CHART_PRICE_SOURCE,
        metrics=metrics,
        retrieved_at=retrieved_at,
    )


def fetch_nasdaq_us_fundamentals(ticker: TickerConfig) -> ValuationSnapshot:
    """Fetch live US-company basics from Nasdaq's public quote pages.

    This is deliberately a *current-report* fallback rather than a historical
    data source: its public summary and EPS views do not expose point-in-time
    historical revisions.  The runner therefore only enables it for a report
    generated for its current date.  Missing fields remain missing; the
    function never guesses a valuation or a consensus range.
    """
    if ticker.market != "us" or not ticker.has_fundamentals:
        raise ValueError("Nasdaq public fundamentals fallback supports US company tickers only")

    retrieved_at = datetime.now(timezone.utc)
    metrics: dict[str, Any] = {}
    errors: list[Exception] = []
    try:
        summary_payload = _nasdaq_get_json(
            NASDAQ_SUMMARY_URL.format(symbol=ticker.symbol),
            params={"assetclass": "stocks"},
        )
        metrics.update(_nasdaq_summary_metrics(summary_payload))
    except (requests.RequestException, ValueError) as exc:
        errors.append(exc)

    try:
        eps_payload = _nasdaq_get_json(
            NASDAQ_EPS_URL.format(symbol=ticker.symbol),
            params={"assetclass": "stocks"},
        )
        metrics.update(_nasdaq_eps_metrics(eps_payload))
    except (requests.RequestException, ValueError) as exc:
        errors.append(exc)

    usable_fields = {
        "market_cap", "analyst_target_mean", "sector", "industry", "ttm_eps", "forward_eps",
        "latest_reported_eps", "latest_eps_estimate", "latest_eps_surprise_pct",
    }
    if not any(metrics.get(key) is not None for key in usable_fields):
        detail = "; ".join(str(error) for error in errors) or "no usable fields"
        raise ValueError(f"Nasdaq public fundamentals returned no usable fields: {detail}")
    return ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=retrieved_at.date(),
        source=NASDAQ_US_FUNDAMENTALS_SOURCE,
        metrics=metrics,
        retrieved_at=retrieved_at,
    )


def fetch_nasdaq_earnings_date(ticker: TickerConfig) -> EarningsDate:
    """Fetch a US company's next earnings date from Nasdaq's public page.

    Nasdaq labels algorithm-derived dates explicitly.  Preserve that distinction
    in ``source`` so the report can lower confidence without pretending an
    estimate is company-confirmed.  This endpoint is current-state only and must
    not be used while regenerating historical reports.
    """
    if ticker.market != "us" or not ticker.has_earnings:
        raise ValueError("Nasdaq earnings calendar supports US company tickers only")

    retrieved_at = datetime.now(timezone.utc)
    payload = _nasdaq_get_json(
        NASDAQ_EARNINGS_DATE_URL.format(symbol=ticker.symbol),
        params={"assetclass": "stocks"},
    )
    try:
        data = payload["data"]
        heading = str(data.get("heading") or "")
        announcement = str(data.get("announcement") or "")
        report_text = str(data.get("reportText") or "")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Nasdaq earnings date returned an unexpected response") from exc
    for pattern, text in ((r"^([A-Za-z0-9.^=-]+)\s+Earnings\b", heading),
                          (r"\bfor\s+([A-Za-z0-9.^=-]+)\s*:", announcement)):
        identity = re.search(pattern, text, re.I)
        if identity and identity.group(1).upper() != ticker.symbol.upper():
            raise ValueError("Nasdaq earnings response ticker does not match the requested ticker")
    earnings_date = _nasdaq_earnings_announcement_date(announcement)
    if earnings_date is None:
        raise EarningsCalendarUnavailable("Nasdaq earnings date did not include a usable date")

    lowered = report_text.lower()
    body_match = re.search(r"report earnings on\s+(\d{1,2}/\d{1,2}/\d{4})", report_text, re.I)
    if body_match and datetime.strptime(body_match.group(1), "%m/%d/%Y").date() != earnings_date:
        raise ValueError("Nasdaq earnings heading and report text disagree on the date")
    if not report_text.strip():
        raise ValueError("Nasdaq earnings date lacks supporting report text")
    if "after market close" in lowered:
        time_of_day = "after_market"
    elif "before market open" in lowered or "before the market opens" in lowered:
        time_of_day = "before_market"
    else:
        time_of_day = "unknown"
    estimated = any(marker in lowered for marker in (
        "estimated to report", "derived from an algorithm", "not confirmed", "unconfirmed",
    ))
    source = NASDAQ_EARNINGS_ESTIMATED_SOURCE if estimated else NASDAQ_EARNINGS_SCHEDULED_SOURCE

    fiscal_year = None
    fiscal_quarter = None
    fiscal_match = re.search(r"fiscal\s+quarter\s+ending\s+([A-Za-z]{3})\s+(\d{4})", report_text, re.I)
    if fiscal_match:
        fiscal_quarter = fiscal_match.group(1).title()
        fiscal_year = int(fiscal_match.group(2))
    eps_estimate = None
    eps_match = re.search(
        r"consensus\s+EPS\s+forecast.*?\$?(-?\d[\d,]*(?:\.\d+)?)",
        report_text,
        re.I,
    )
    if eps_match:
        eps_estimate = _nasdaq_number(eps_match.group(1))

    return EarningsDate(
        ticker=ticker.symbol,
        company_name=ticker.company_name,
        earnings_date=earnings_date,
        time_of_day=time_of_day,
        fiscal_quarter=fiscal_quarter,
        fiscal_year=fiscal_year,
        eps_estimate=eps_estimate,
        revenue_estimate=None,
        source=source,
        source_retrieved_at=retrieved_at,
    )


def _nasdaq_earnings_announcement_date(value: str) -> date | None:
    match = re.search(r"([A-Za-z]{3})\s+(\d{1,2}),\s+(\d{4})", value)
    if not match:
        return None
    try:
        return datetime.strptime(" ".join(match.groups()), "%b %d %Y").date()
    except ValueError:
        return None


def fetch_coinbase_crypto_price_valuation(
    ticker: TickerConfig,
    *,
    as_of: date | None = None,
) -> ValuationSnapshot:
    """Fetch supported crypto OHLCV daily candles from public Coinbase Exchange.

    The public candles endpoint is capped at 300 periods per request.  Fetch
    a bounded two-year history in chronological chunks so the technical
    snapshot has the same OHLCV-derived semantics as the primary provider.
    ``as_of`` bounds historical report runs and prevents future prices from
    entering a regenerated dated report.
    """
    if ticker.market != "crypto":
        raise ValueError("Coinbase public fallback supports crypto tickers only")
    product_id = COINBASE_CRYPTO_PRODUCTS.get(ticker.symbol.upper())
    if product_id is None:
        raise ValueError(f"Coinbase public fallback has no configured product for {ticker.symbol}")

    retrieved_at = datetime.now(timezone.utc)
    requested_end = min(as_of or retrieved_at.date(), last_completed_daily_date("crypto", retrieved_at))
    requested_start = requested_end - timedelta(days=730)
    rows: list[Any] = []
    chunk_start = requested_start
    while chunk_start <= requested_end:
        # Coinbase permits a maximum of 300 candles.  Its boundaries are
        # inclusive, so each chunk spans at most 300 calendar sessions.
        chunk_end = min(chunk_start + timedelta(days=299), requested_end)
        params = {
            "start": f"{chunk_start.isoformat()}T00:00:00Z",
            "end": f"{chunk_end.isoformat()}T00:00:00Z",
            "granularity": 86400,
        }
        with coinbase_request_gate():
            response = requests.get(
                COINBASE_EXCHANGE_CANDLES_URL.format(product_id=product_id),
                params=params,
                headers=_NASDAQ_HISTORY_HEADERS,
                timeout=COINBASE_TIMEOUT,
            )
        response.raise_for_status()
        try:
            chunk_rows = response.json()
        except ValueError as exc:
            raise ValueError("Coinbase public candles endpoint returned invalid JSON") from exc
        if not isinstance(chunk_rows, list):
            raise ValueError("Coinbase public candles endpoint returned an unexpected response")
        rows.extend(chunk_rows)
        chunk_start = chunk_end + timedelta(days=1)

    history = _coinbase_candles_to_frame(rows, requested_end)
    if history.empty:
        raise ValueError(f"Coinbase public candles endpoint returned no usable prices for {ticker.symbol}")
    technical = technical_indicators_from_history(history)
    closes = [_finite_float(value) for value in history["Close"].tolist()]
    valid_closes = [value for value in closes if value is not None and value > 0]
    if not valid_closes:
        raise ValueError(f"Coinbase public candles endpoint returned no valid close for {ticker.symbol}")
    latest_index = history.index[-1]
    latest_date = latest_index.date() if hasattr(latest_index, "date") else requested_end
    metrics = normalize_yfinance_metrics({})
    metrics.update(empty_analyst_target_metrics())
    metrics.update(empty_estimate_metrics())
    metrics.update(technical)
    metrics["last_close"] = valid_closes[-1]
    metrics["previous_close"] = valid_closes[-2] if len(valid_closes) >= 2 else None
    return ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=latest_date,
        source=COINBASE_CRYPTO_PRICE_SOURCE,
        metrics=metrics,
        retrieved_at=retrieved_at,
    )


def _coinbase_candles_to_frame(rows: Any, requested_end: date) -> pd.DataFrame:
    """Normalize Coinbase `[time, low, high, open, close, volume]` candles."""
    records: dict[date, dict[str, float | datetime]] = {}
    if not isinstance(rows, list):
        return pd.DataFrame()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        timestamp = _finite_float(row[0])
        low = _finite_float(row[1])
        high = _finite_float(row[2])
        open_price = _finite_float(row[3])
        close = _finite_float(row[4])
        volume = _finite_float(row[5])
        if (
            timestamp is None
            or close is None
            or close <= 0
            or low is None
            or high is None
            or open_price is None
        ):
            continue
        try:
            session_datetime = datetime.fromtimestamp(timestamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            continue
        session_date = session_datetime.date()
        if session_date > requested_end:
            continue
        records[session_date] = {
            "Date": session_datetime,
            "Open": open_price,
            "High": high,
            "Low": low,
            "Close": close,
            "Volume": max(0.0, volume or 0.0),
        }
    if not records:
        return pd.DataFrame()
    return pd.DataFrame.from_records(list(records.values())).set_index("Date").sort_index()


def _nasdaq_get_json(url: str, *, params: dict[str, object]) -> dict[str, Any]:
    """Bound and retry the public Nasdaq web endpoints once for transient loss."""
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with nasdaq_history_request_gate():
                response = requests.get(
                    url,
                    params=params,
                    headers=_NASDAQ_HISTORY_HEADERS,
                    timeout=NASDAQ_HISTORY_TIMEOUT,
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Nasdaq public endpoint returned a non-object payload")
            return payload
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt == 0:
                sleep(0.5)
    assert last_error is not None
    raise last_error


def _nasdaq_summary_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        summary = payload["data"]["summaryData"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Nasdaq public summary returned an unexpected response") from exc
    if not isinstance(summary, dict):
        raise ValueError("Nasdaq public summary did not include summary data")

    def value(name: str) -> Any:
        row = summary.get(name)
        return row.get("value") if isinstance(row, dict) else None

    metrics: dict[str, Any] = {}
    market_cap = _nasdaq_number(value("MarketCap"))
    if market_cap is not None and market_cap > 0:
        metrics["market_cap"] = market_cap
    one_year_target = _nasdaq_number(value("OneYrTarget"))
    if one_year_target is not None and one_year_target > 0:
        # Nasdaq's public page exposes one target, not a distribution.  Store
        # it as the existing mean-target field while presentation names its
        # actual source instead of claiming an analyst-count consensus.
        metrics["analyst_target_mean"] = one_year_target
    for raw_key, metric_key in (("Sector", "sector"), ("Industry", "industry")):
        raw = value(raw_key)
        if isinstance(raw, str) and raw.strip() and raw.strip().upper() != "N/A":
            metrics[metric_key] = raw.strip()
    return metrics


def _nasdaq_eps_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        rows = payload["data"]["earningsPerShare"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Nasdaq public EPS returned an unexpected response") from exc
    if not isinstance(rows, list):
        raise ValueError("Nasdaq public EPS did not include a row list")

    quarters: dict[str, dict[int, tuple[float | None, float | None]]] = {
        "previousquarter": {}, "upcomingquarter": {},
    }
    undated: set[str] = set()
    observed = datetime.now(timezone.utc)
    observed_serial = observed.year*12+observed.month-1
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_type = str(row.get("type", "")).lower()
        if row_type not in quarters:
            continue
        raw_period = str(row.get("period") or "").strip()
        match = re.fullmatch(r"([A-Za-z]+)\s+(\d{4})", raw_period)
        months = {name.lower(): number for names in (calendar.month_abbr, calendar.month_name)
                  for number, name in enumerate(names) if number}
        month = months.get(match.group(1).lower()) if match else None
        if match is None or month is None:
            undated.add(row_type)
            continue
        serial = int(match.group(2))*12 + month-1
        if row_type == "previousquarter" and serial > observed_serial:
            undated.add(row_type)
            continue
        earnings = None if isinstance(row.get("earnings"), bool) else _finite_float(row.get("earnings"))
        consensus = None if isinstance(row.get("consensus"), bool) else _finite_float(row.get("consensus"))
        if serial in quarters[row_type] and quarters[row_type][serial] != (earnings, consensus):
            raise ValueError("Nasdaq EPS contains conflicting observations for one quarter")
        quarters[row_type][serial] = (earnings, consensus)
    if set(quarters["previousquarter"]) & set(quarters["upcomingquarter"]):
        raise ValueError("Nasdaq EPS assigns one quarter to both actual and forecast periods")

    previous = sorted(quarters["previousquarter"].items())
    upcoming = sorted(quarters["upcomingquarter"].items())
    reported = [(serial, values) for serial, values in previous if values[0] is not None]
    # A fresh HTTP response can still contain years-old fiscal observations.
    # This is a conservative source-freshness policy, not a filing deadline:
    # allow annual-report lag (including foreign issuers) while refusing to
    # promote an obsolete quarter series to current TTM/latest EPS.
    reported_period = None
    if reported:
        year, month = divmod(reported[-1][0], 12)
        reported_period = f"{year:04d}-{month+1:02d}"
    reported_current = reported_quarter_is_current(reported_period, observed.date())
    periods: dict[str, str] = {}
    metrics: dict[str, Any] = {"period_schema_version": PERIOD_SCHEMA_VERSION, "metric_periods": periods}
    if reported_period:
        metrics["reported_eps_period"] = reported_period
        metrics["reported_eps_observed_on"] = observed.date().isoformat()
        metrics["reported_eps_age_months"] = observed_serial-reported[-1][0]
    if (reported and not reported_current) or "previousquarter" in undated:
        metrics["unverified_period_fields"] = [
            "ttm_eps", "latest_reported_eps", "latest_eps_estimate", "latest_eps_surprise_pct",
        ]
        detail = (f"最近實際財務期間為 {reported_period}，超過 {NASDAQ_REPORTED_MAX_AGE_MONTHS} 個月來源新鮮度上限"
                  if reported and not reported_current else "實際季度日期含未來或無法辨識的期間")
        metrics["period_warnings"] = [f"Nasdaq 已公布 EPS 期間未確認：{detail}；本次不作目前 TTM 或最新季度數值。"]

    def complete_four(selected, value_index):
        return (len(selected) == 4
                and all(selected[i][0]-selected[i-1][0] == 3 for i in range(1, 4))
                and all(values[value_index] is not None for _, values in selected))

    if reported_current and "previousquarter" not in undated and complete_four(previous[-4:], 0):
        metrics["ttm_eps"] = round(sum(values[0] for _, values in previous[-4:]), 4)
        periods["ttm_eps"] = "TTM"
    if ("upcomingquarter" not in undated and complete_four(upcoming[:4], 1)
            # Consecutive labels establish a rolling horizon only when the
            # first forecast is the quarter ending in the observation month
            # or its next two months. An old/remote four-quarter response is
            # not NTM merely because its rows are marked UpcomingQuarter.
            and observed_serial <= upcoming[0][0] <= observed_serial+2
            and (not previous or upcoming[0][0] == previous[-1][0]+3)):
        # This is a rolling four-quarter forecast, never an annual fiscal
        # estimate. The endpoint does not establish a GAAP/normalized basis.
        metrics["forward_eps"] = round(sum(values[1] for _, values in upcoming[:4]), 4)
        periods["forward_eps"] = "NTM"
    if reported_current and "previousquarter" not in undated:
        _, (latest_eps, latest_estimate) = reported[-1]
        metrics["latest_reported_eps"] = latest_eps
        periods["latest_reported_eps"] = "LATEST_REPORTED_QUARTER"
        if latest_estimate is not None:
            metrics["latest_eps_estimate"] = latest_estimate
            periods["latest_eps_estimate"] = "LATEST_REPORTED_QUARTER"
            if latest_estimate != 0:
                metrics["latest_eps_surprise_pct"] = round(
                    (latest_eps - latest_estimate) / abs(latest_estimate) * 100.0,
                    2,
                )
                periods["latest_eps_surprise_pct"] = "LATEST_REPORTED_QUARTER"
    if reported_current:
        metrics["reported_eps_periods"] = {key: reported_period for key in NASDAQ_REPORTED_PERIODS if key in metrics}
    return metrics


def _nasdaq_history_to_frame(rows: Any) -> pd.DataFrame:
    """Normalize Nasdaq's reverse-chronological display rows into OHLCV bars."""
    records: list[dict[str, float | datetime]] = []
    if not isinstance(rows, list):
        return pd.DataFrame()
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = row.get("date")
        try:
            session_date = datetime.strptime(str(raw_date), "%m/%d/%Y")
        except (TypeError, ValueError):
            continue
        close = _nasdaq_number(row.get("close"))
        if close is None or close <= 0:
            continue
        high = _nasdaq_number(row.get("high")) or close
        low = _nasdaq_number(row.get("low")) or close
        open_price = _nasdaq_number(row.get("open")) or close
        volume = _nasdaq_number(row.get("volume")) or 0.0
        records.append({
            "Date": session_date,
            "Open": open_price,
            "High": high,
            "Low": low,
            "Close": close,
            "Volume": max(0.0, volume),
        })
    if not records:
        return pd.DataFrame()
    return pd.DataFrame.from_records(records).set_index("Date").sort_index()


def _yahoo_chart_to_frame(
    timestamps: Any,
    quote: Any,
    adjusted_closes: Any,
) -> pd.DataFrame:
    """Normalize Yahoo Chart arrays and apply its split/dividend adjustment."""
    if not isinstance(timestamps, list) or not isinstance(quote, dict):
        return pd.DataFrame()
    arrays = {
        "Open": quote.get("open"),
        "High": quote.get("high"),
        "Low": quote.get("low"),
        "Close": quote.get("close"),
        "Volume": quote.get("volume"),
    }
    if any(not isinstance(values, list) for values in arrays.values()):
        return pd.DataFrame()

    records: list[dict[str, float | datetime]] = []
    for index, raw_timestamp in enumerate(timestamps):
        try:
            session_date = datetime.fromtimestamp(int(raw_timestamp), timezone.utc)
            raw_close = _finite_float(arrays["Close"][index])
        except (IndexError, TypeError, ValueError, OverflowError):
            continue
        if raw_close is None or raw_close <= 0:
            continue
        adjusted_close = (
            _finite_float(adjusted_closes[index])
            if isinstance(adjusted_closes, list) and index < len(adjusted_closes)
            else None
        )
        factor = adjusted_close / raw_close if adjusted_close and adjusted_close > 0 else 1.0
        record: dict[str, float | datetime] = {
            "Date": session_date,
            "Close": adjusted_close or raw_close,
            "Volume": max(0.0, _finite_float(arrays["Volume"][index]) or 0.0),
        }
        for key in ("Open", "High", "Low"):
            try:
                value = _finite_float(arrays[key][index])
            except (IndexError, TypeError):
                value = None
            record[key] = (value * factor) if value is not None else record["Close"]
        records.append(record)
    if not records:
        return pd.DataFrame()
    return pd.DataFrame.from_records(records).set_index("Date").sort_index()


def _nasdaq_number(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.replace("$", "").replace(",", "").strip()
    return _finite_float(value)


def _fetch_yfinance_valuation(ticker: TickerConfig) -> ValuationSnapshot:
    retrieved_at = datetime.now(timezone.utc)
    yf_ticker = yf.Ticker(ticker.symbol)
    has_fundamentals = ticker.has_fundamentals and ticker.market != "crypto"
    # Yahoo does not expose quoteSummary fundamentals for many ETFs. Avoid that
    # endpoint for assets configured without fundamentals; technical data remains available.
    info = _safe_info(yf_ticker) if has_fundamentals else {}
    metrics = normalize_yfinance_metrics(info)
    if has_fundamentals:
        metrics.update(fetch_yfinance_analyst_targets(yf_ticker, metrics))
    else:
        metrics.update(empty_analyst_target_metrics())
    if ticker.has_earnings:
        estimates = fetch_yfinance_eps_metrics(yf_ticker, metrics)
        periods = {**metrics.get("metric_periods", {}), **estimates.get("metric_periods", {})}
        metrics.update(estimates)
        metrics["metric_periods"] = periods
    else:
        # Assets without fundamentals have no analyst estimates; keep the keys so downstream
        # consumers see a consistent metrics shape.
        metrics.update(empty_estimate_metrics())
    technical = fetch_technical_indicators(yf_ticker, market=ticker.market, as_of=retrieved_at)
    metrics.update(technical)
    close = _finite_float(metrics.get("last_close"))
    for pe_key, eps_key in (("trailing_pe", "ttm_eps"), ("forward_pe", "forward_eps")):
        eps = _finite_float(metrics.get(eps_key))
        # Quote-summary multiples may use an intraday price. Match the
        # displayed completed close whenever the denominator is available.
        if eps is not None:
            metrics[pe_key] = close/eps if close is not None and eps > 0 else None
    return ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=retrieved_at.date(),
        source="yfinance",
        metrics=sanitize_period_metrics(metrics, "yfinance"),
        retrieved_at=retrieved_at,
    )


def fetch_moving_averages(
    yf_ticker: Any,
    period: str = TECHNICAL_HISTORY_PERIOD,
) -> dict[str, float | None]:
    """Compute simple moving averages from recent close history.

    Returns the configured SMA periods, or `None` when history is insufficient.
    Failures are swallowed: a missing MA degrades the trend display, never the run.
    """
    sma_keys = tuple(f"sma_{window}" for window in MOVING_AVERAGE_PERIODS)
    empty = {k: None for k in sma_keys}
    try:
        hist = yf_ticker.history(period=period, auto_adjust=True, timeout=YF_HISTORY_TIMEOUT)
    except Exception:
        return empty
    if hist is None or hist.empty or "Close" not in hist.columns:
        return empty
    hist, _regime = _latest_technical_history_regime(hist)
    closes = _series_floats(hist["Close"])
    return {
        f"sma_{window}": _mean_last_n(closes, window)
        for window in MOVING_AVERAGE_PERIODS
    }


def fetch_technical_indicators(
    yf_ticker: Any,
    period: str = TECHNICAL_HISTORY_PERIOD,
    *,
    market: str | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    empty = empty_technical_indicators()
    if market is not None:
        empty.update({"last_close": None, "previous_close": None,
                      "fifty_two_week_high": None, "fifty_two_week_low": None})
    try:
        hist = yf_ticker.history(period=period, auto_adjust=market is None, timeout=YF_HISTORY_TIMEOUT)
    except Exception:
        return empty
    if market is None:
        return technical_indicators_from_history(hist)
    instant = as_of or datetime.now(timezone.utc)
    hist = completed_daily_history(hist, market, instant)
    if hist is None or hist.empty or "Close" not in hist.columns:
        return empty
    # Display completed traded closes; adjusted OHLC is for technicals only.
    adjusted = hist.copy()
    if "Adj Close" in adjusted.columns:
        factor = pd.to_numeric(adjusted["Adj Close"], errors="coerce") / pd.to_numeric(adjusted["Close"], errors="coerce")
        factor = factor.where(factor.map(lambda x: math.isfinite(x) and x > 0), 1.0)
        for key in ("Open", "High", "Low", "Close"):
            if key in adjusted.columns:
                adjusted[key] = pd.to_numeric(adjusted[key], errors="coerce") * factor
    metrics = technical_indicators_from_history(adjusted)
    recent = hist.loc[hist.index.date > last_completed_daily_date(market, instant)-timedelta(weeks=52)]
    highs = [_finite_float(x) for x in recent.get("High", [])]
    lows = [_finite_float(x) for x in recent.get("Low", [])]
    metrics.update({
        "last_close": _finite_float(hist["Close"].iloc[-1]),
        "previous_close": _finite_float(hist["Close"].iloc[-2]) if len(hist) >= 2 else None,
        "fifty_two_week_high": max((x for x in highs if x is not None and x > 0), default=None),
        "fifty_two_week_low": min((x for x in lows if x is not None and x > 0), default=None),
        "price_basis": "completed_daily_close",
        "price_history_as_of_date": hist.index[-1].date().isoformat(),
    })
    return metrics


def empty_technical_indicators() -> dict[str, Any]:
    """Return the stable technical metric shape used by live and replay paths."""
    numeric_keys = (
        "sma_5",
        "sma_10",
        "sma_20",
        "sma_60",
        "sma_120",
        "sma_200",
        "sma_240",
        "rsi_14",
        "return_5d",
        "return_20d",
        "return_60d",
        "return_120d",
        "prior_20d_high",
        "prior_20d_low",
        "sma_20_slope_5d",
        "volume_vs_20d",
        "avg_volume_20d",
        "avg_dollar_volume_20d",
        "atr_20",
        "atr_20_percent",
        "move_vs_atr",
        "gap_percent",
        "atr_10_percent",
        "atr_contraction_ratio",
        "bb_width_20_percent",
        "bb_width_20_percentile",
        "volume_5d_vs_20d",
        "breakout_days_ago",
        "breakout_pivot",
        "breakout_hold_pct",
        "breakout_volume_vs_20d",
    )
    empty: dict[str, Any] = {key: None for key in numeric_keys}
    empty.update({
        "chart_dates_60": [],
        "chart_close_60": [],
        "chart_high_60": [],
        "chart_low_60": [],
        "chart_volume_60": [],
        "chart_sma20_60": [],
        "chart_sma60_60": [],
        "technical_history_version": TECHNICAL_HISTORY_VERSION,
        "price_regime_change_date": None,
        "price_regime_change_pct": None,
        "price_history_sessions": 0,
        "price_history_as_of_date": None,
    })
    return empty


def technical_indicators_from_history(
    hist: Any,
    *,
    include_chart: bool = True,
    chart_history_limit: int | None = None,
) -> dict[str, Any]:
    """Compute the live technical snapshot from only the supplied OHLCV rows."""
    empty = empty_technical_indicators()
    if hist is None or hist.empty or "Close" not in hist.columns:
        return empty
    hist, regime = _latest_technical_history_regime(hist)
    if hist is None or hist.empty:
        return {**empty, **regime}
    closes = _series_floats(hist["Close"])
    quality = compute_move_quality_metrics(hist)
    trend_structure = compute_trend_structure_metrics(hist)
    right_side_setup = compute_right_side_setup_metrics(hist)
    price_chart = (
        compute_price_chart_metrics(
            hist.tail(chart_history_limit)
            if chart_history_limit is not None
            else hist
        )
        if include_chart
        else compute_price_chart_metrics(None)
    )
    return {
        **{
            f"sma_{window}": _mean_last_n(closes, window)
            for window in MOVING_AVERAGE_PERIODS
        },
        "rsi_14": compute_rsi(closes, 14),
        "return_5d": _n_session_return(closes, 5),
        "return_20d": _n_session_return(closes, 20),
        "return_60d": _n_session_return(closes, 60),
        "return_120d": _n_session_return(closes, 120),
        **trend_structure,
        **quality,
        **right_side_setup,
        **price_chart,
        **regime,
    }


def compute_price_chart_metrics(hist: Any, window: int = 60) -> dict[str, Any]:
    """Return aligned OHLCV chart data and liquidity from one history frame."""
    empty: dict[str, Any] = {
        "avg_volume_20d": None,
        "avg_dollar_volume_20d": None,
        "chart_dates_60": [],
        "chart_close_60": [],
        "chart_high_60": [],
        "chart_low_60": [],
        "chart_volume_60": [],
        "chart_sma20_60": [],
        "chart_sma60_60": [],
    }
    if hist is None or hist.empty or "Close" not in hist.columns or window <= 0:
        return empty

    rows: list[dict[str, Any]] = []
    try:
        for index, row in hist.iterrows():
            close = _finite_float(row.get("Close"))
            if close is None or close <= 0:
                continue
            high = _finite_float(row.get("High")) or close
            low = _finite_float(row.get("Low")) or close
            volume = _finite_float(row.get("Volume")) or 0.0
            try:
                label = index.date().isoformat()
            except (AttributeError, TypeError, ValueError):
                label = str(index).split(" ", 1)[0]
            rows.append({
                "date": label,
                "close": close,
                "high": high,
                "low": low,
                "volume": max(0.0, volume),
            })
    except (AttributeError, TypeError, ValueError):
        return empty
    if not rows:
        return empty

    closes = [row["close"] for row in rows]
    sma20 = _rolling_means(closes, 20)
    sma60 = _rolling_means(closes, 60)
    start = max(0, len(rows) - window)
    visible = rows[start:]

    liquid_rows = [row for row in rows[-20:] if row["volume"] > 0]
    avg_volume = None
    avg_dollar_volume = None
    if liquid_rows:
        avg_volume = sum(row["volume"] for row in liquid_rows) / len(liquid_rows)
        avg_dollar_volume = sum(row["close"] * row["volume"] for row in liquid_rows) / len(liquid_rows)

    return {
        "avg_volume_20d": round(avg_volume, 2) if avg_volume is not None else None,
        "avg_dollar_volume_20d": round(avg_dollar_volume, 2) if avg_dollar_volume is not None else None,
        "chart_dates_60": [row["date"] for row in visible],
        "chart_close_60": [round(row["close"], 4) for row in visible],
        "chart_high_60": [round(row["high"], 4) for row in visible],
        "chart_low_60": [round(row["low"], 4) for row in visible],
        "chart_volume_60": [round(row["volume"], 2) for row in visible],
        "chart_sma20_60": [round(value, 4) if value is not None else None for value in sma20[start:]],
        "chart_sma60_60": [round(value, 4) if value is not None else None for value in sma60[start:]],
    }


def _rolling_means(values: list[float], period: int) -> list[float | None]:
    result: list[float | None] = []
    running = 0.0
    for index, value in enumerate(values):
        running += value
        if index >= period:
            running -= values[index - period]
        result.append(running / period if index + 1 >= period else None)
    return result


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _n_session_return(closes: list[float], n: int) -> float | None:
    if not closes or len(closes) <= n:
        return None
    last = closes[-1]
    base = closes[-(n + 1)]
    if not base:
        return None
    return round((last - base) / base * 100, 2)


def _mean_last_n(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def _series_floats(series: Any) -> list[float]:
    """Coerce a pandas column to floats, dropping NaN and any non-numeric cells.

    A single malformed value in a yfinance frame must not crash the whole run,
    so unconvertible entries are skipped rather than raising.
    """
    out: list[float] = []
    for value in series.dropna().tolist():
        try:
            out.append(float(value))
        except (TypeError, ValueError):
            continue
    return out


def _history_index_date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        normalized = value.date()
    except (AttributeError, TypeError, ValueError):
        normalized = None
    if isinstance(normalized, date):
        return normalized.isoformat()
    try:
        return date.fromisoformat(str(value).split(" ", 1)[0]).isoformat()
    except (TypeError, ValueError):
        return None


def _latest_technical_history_regime(hist: Any) -> tuple[Any, dict[str, Any]]:
    """Keep technical calculations inside the latest comparable price regime.

    Some feeds leave pre-split prices unadjusted even when ``auto_adjust`` is
    enabled. Mixing both regimes corrupts RSI, moving averages, ATR, and price
    levels. A large discontinuity therefore resets the technical history; no
    split ratio is guessed or interpolated.
    """
    metadata: dict[str, Any] = {
        "technical_history_version": TECHNICAL_HISTORY_VERSION,
        "price_regime_change_date": None,
        "price_regime_change_pct": None,
        "price_history_sessions": 0,
        "price_history_as_of_date": None,
    }
    if hist is None or hist.empty or "Close" not in hist.columns:
        return hist, metadata

    try:
        close_values = [_finite_float(value) for value in hist["Close"].tolist()]
        valid_positions = [
            index
            for index, value in enumerate(close_values)
            if value is not None and value > 0
        ]
        frame = hist.iloc[valid_positions]
        if "Volume" in frame.columns:
            volumes = [_finite_float(value) for value in frame["Volume"].tolist()]
            if any(value is not None and value > 0 for value in volumes):
                active_positions = [
                    index
                    for index, value in enumerate(volumes)
                    if value is not None and value > 0
                ]
                frame = frame.iloc[active_positions]
    except (AttributeError, KeyError, TypeError, ValueError):
        return hist, metadata

    if frame.empty:
        return frame, metadata

    closes = [_finite_float(value) for value in frame["Close"].tolist()]
    reset_position: int | None = None
    reset_change: float | None = None
    for index in range(1, len(closes)):
        previous = closes[index - 1]
        current = closes[index]
        if previous in (None, 0) or current is None:
            continue
        change_pct = (current - previous) / previous * 100.0
        if abs(current - previous) * 100 >= previous * PRICE_BREAK_PCT:
            reset_position = index
            reset_change = change_pct

    if reset_position is not None and reset_change is not None:
        frame = frame.iloc[reset_position:]
        label = frame.index[0]
        metadata["price_regime_change_date"] = _history_index_date(label)
        metadata["price_regime_change_pct"] = round(reset_change, 2)

    metadata["price_history_sessions"] = len(frame)
    metadata["price_history_as_of_date"] = _history_index_date(frame.index[-1])
    return frame, metadata


def compute_rsi(values: list[float], period: int = 14) -> float | None:
    if period <= 0 or len(values) < period + 1:
        return None
    deltas = [values[idx] - values[idx - 1] for idx in range(1, len(values))]
    recent = deltas[-period:]
    gains = [delta for delta in recent if delta > 0]
    losses = [-delta for delta in recent if delta < 0]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def compute_trend_structure_metrics(hist: Any) -> dict[str, float | None]:
    """Compute breakout levels and a short SMA20 slope from daily candles.

    ``prior_20d_high`` and ``prior_20d_low`` exclude the latest session so a
    close can genuinely qualify as a new 20-session breakout or breakdown.
    The slope compares today''s 20D SMA with its value five sessions earlier.
    """
    keys = ("prior_20d_high", "prior_20d_low", "sma_20_slope_5d")
    empty = {key: None for key in keys}
    if hist is None or hist.empty or "Close" not in hist.columns:
        return empty

    closes = _series_floats(hist["Close"])
    if len(closes) < 21:
        return empty

    result = dict(empty)
    if "High" in hist.columns:
        highs = _series_floats(hist["High"])
        if len(highs) >= 21:
            result["prior_20d_high"] = round(max(highs[-21:-1]), 4)
    if "Low" in hist.columns:
        lows = _series_floats(hist["Low"])
        if len(lows) >= 21:
            result["prior_20d_low"] = round(min(lows[-21:-1]), 4)

    if len(closes) >= 25:
        current_sma20 = _mean_last_n(closes, 20)
        prior_sma20 = _mean_last_n(closes[-25:-5], 20)
        if current_sma20 is not None and prior_sma20 not in (None, 0):
            result["sma_20_slope_5d"] = round((current_sma20 - prior_sma20) / prior_sma20 * 100.0, 2)
    return result

def compute_move_quality_metrics(hist: Any) -> dict[str, float | None]:
    keys = ("volume_vs_20d", "atr_20", "atr_20_percent", "move_vs_atr", "gap_percent")
    empty = {k: None for k in keys}
    required = {"Open", "High", "Low", "Close"}
    if hist is None or hist.empty or not required.issubset(set(hist.columns)):
        return empty

    closes = _series_floats(hist["Close"])
    highs = _series_floats(hist["High"])
    lows = _series_floats(hist["Low"])
    opens = _series_floats(hist["Open"])
    if len(closes) < 21 or len(highs) < 21 or len(lows) < 21 or len(opens) < 2:
        return empty

    latest_close = closes[-1]
    prev_close = closes[-2]
    latest_open = opens[-1]
    if latest_close == 0 or prev_close == 0:
        return empty

    true_ranges: list[float] = []
    start = max(1, len(closes) - 20)
    for idx in range(start, len(closes)):
        true_ranges.append(max(
            highs[idx] - lows[idx],
            abs(highs[idx] - closes[idx - 1]),
            abs(lows[idx] - closes[idx - 1]),
        ))
    atr_20 = sum(true_ranges) / len(true_ranges) if true_ranges else None

    volume_vs_20d = None
    if "Volume" in hist.columns:
        volumes = _series_floats(hist["Volume"])
        if len(volumes) >= 21:
            prior_20 = [v for v in volumes[-21:-1] if v > 0]
            if prior_20:
                volume_vs_20d = volumes[-1] / (sum(prior_20) / len(prior_20))

    move_vs_atr = None
    atr_20_percent = None
    if atr_20 and atr_20 > 0:
        move_vs_atr = abs(latest_close - prev_close) / atr_20
        atr_20_percent = atr_20 / latest_close * 100.0

    gap_percent = (latest_open - prev_close) / prev_close * 100.0

    return {
        "volume_vs_20d": round(volume_vs_20d, 2) if volume_vs_20d is not None else None,
        "atr_20": round(atr_20, 2) if atr_20 is not None else None,
        "atr_20_percent": round(atr_20_percent, 2) if atr_20_percent is not None else None,
        "move_vs_atr": round(move_vs_atr, 2) if move_vs_atr is not None else None,
        "gap_percent": round(gap_percent, 2),
    }


def compute_right_side_setup_metrics(hist: Any) -> dict[str, float | None]:
    """Measure base contraction and recent breakout retention from daily candles."""
    keys = (
        "atr_10_percent",
        "atr_contraction_ratio",
        "bb_width_20_percent",
        "bb_width_20_percentile",
        "volume_5d_vs_20d",
        "breakout_days_ago",
        "breakout_pivot",
        "breakout_hold_pct",
        "breakout_volume_vs_20d",
    )
    empty = {key: None for key in keys}
    required = {"High", "Low", "Close"}
    if hist is None or hist.empty or not required.issubset(set(hist.columns)):
        return empty

    closes = _series_floats(hist["Close"])
    highs = _series_floats(hist["High"])
    lows = _series_floats(hist["Low"])
    count = min(len(closes), len(highs), len(lows))
    if count < 21:
        return empty
    closes, highs, lows = closes[-count:], highs[-count:], lows[-count:]

    result = dict(empty)
    atr_10 = _average_true_range(highs, lows, closes, 10)
    atr_20 = _average_true_range(highs, lows, closes, 20)
    if atr_10 is not None and closes[-1] > 0:
        result["atr_10_percent"] = round(atr_10 / closes[-1] * 100.0, 2)
    if atr_10 is not None and atr_20 not in (None, 0):
        result["atr_contraction_ratio"] = round(atr_10 / atr_20, 2)

    if len(closes) >= 40:
        widths = [
            width
            for end in range(20, len(closes) + 1)
            if (width := _bollinger_width_percent(closes[end - 20:end])) is not None
        ]
        if widths:
            current_width = widths[-1]
            result["bb_width_20_percent"] = round(current_width, 2)
            result["bb_width_20_percentile"] = round(
                sum(width <= current_width for width in widths) / len(widths) * 100.0,
                1,
            )

    volumes: list[float] = []
    if "Volume" in hist.columns:
        candidate = _series_floats(hist["Volume"])
        if len(candidate) == count:
            volumes = candidate
    if len(volumes) >= 25:
        recent = [value for value in volumes[-5:] if value > 0]
        baseline = [value for value in volumes[-25:-5] if value > 0]
        if recent and baseline:
            result["volume_5d_vs_20d"] = round(
                (sum(recent) / len(recent)) / (sum(baseline) / len(baseline)),
                2,
            )

    for days_ago in range(min(5, count - 20)):
        idx = count - 1 - days_ago
        pivot = max(highs[idx - 20:idx])
        if pivot <= 0 or closes[idx] <= pivot:
            continue
        event_volume = None
        if len(volumes) == count:
            baseline = [value for value in volumes[idx - 20:idx] if value > 0]
            if baseline and volumes[idx] > 0:
                event_volume = volumes[idx] / (sum(baseline) / len(baseline))
        result["breakout_days_ago"] = float(days_ago)
        result["breakout_pivot"] = round(pivot, 4)
        result["breakout_hold_pct"] = round((closes[-1] - pivot) / pivot * 100.0, 2)
        result["breakout_volume_vs_20d"] = round(event_volume, 2) if event_volume is not None else None
        break

    return result


def _average_true_range(highs: list[float], lows: list[float], closes: list[float], period: int) -> float | None:
    if period <= 0 or len(closes) < period + 1:
        return None
    start = max(1, len(closes) - period)
    true_ranges = [
        max(
            highs[idx] - lows[idx],
            abs(highs[idx] - closes[idx - 1]),
            abs(lows[idx] - closes[idx - 1]),
        )
        for idx in range(start, len(closes))
    ]
    return sum(true_ranges) / len(true_ranges) if true_ranges else None


def _bollinger_width_percent(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    average = sum(values) / len(values)
    if average == 0:
        return None
    variance = sum((value - average) ** 2 for value in values) / len(values)
    return math.sqrt(variance) * 4.0 / average * 100.0

def _safe_info(yf_ticker: Any) -> dict[str, Any]:
    try:
        info = yf_ticker.get_info()
    except Exception:
        info = getattr(yf_ticker, "info", {}) or {}
    return info or {}


def empty_estimate_metrics() -> dict[str, float | None]:
    """All analyst-estimate metric keys set to None."""
    return {
        "next_fy_eps": None,
        "eps_growth_pct": None,
        "fy1_eps_revision_30d": None,
        "fy1_eps_revision_up_30d": None,
        "fy1_eps_revision_down_30d": None,
        "next_q_revenue": None,
        "next_q_revenue_growth_pct": None,
        "next_fy_revenue": None,
        "revenue_growth_pct": None,
        "fy1_revenue_revision_30d": None,
        "next_q_revenue_revision_30d": None,
        "latest_reported_eps": None,
        "latest_eps_estimate": None,
        "latest_eps_surprise_pct": None,
        "latest_reported_revenue": None,
        "latest_revenue_estimate": None,
        "latest_revenue_surprise_pct": None,
    }


def empty_analyst_target_metrics() -> dict[str, float | None]:
    """All analyst-consensus target fields set to None."""
    return {
        "analyst_target_low": None,
        "analyst_target_mean": None,
        "analyst_target_median": None,
        "analyst_target_high": None,
        "analyst_opinion_count": None,
    }


def fetch_yfinance_analyst_targets(
    yf_ticker: Any,
    base_metrics: dict[str, Any] | None = None,
) -> dict[str, float | None]:
    """Normalize Yahoo's aggregate analyst targets without requiring paid data.

    Quote info usually contains these values already. The dedicated yfinance
    endpoint is only used to fill gaps, keeping failures and unsupported
    regional coverage quiet.
    """
    metrics = empty_analyst_target_metrics()
    base = base_metrics or {}
    for key in metrics:
        metrics[key] = _clean_float(base.get(key))

    target_keys = (
        "analyst_target_low",
        "analyst_target_mean",
        "analyst_target_median",
        "analyst_target_high",
    )
    if any(metrics[key] is None for key in target_keys):
        try:
            raw_targets = yf_ticker.get_analyst_price_targets()
        except Exception:
            raw_targets = None
        if isinstance(raw_targets, dict):
            for key, source_key in (
                ("analyst_target_low", "low"),
                ("analyst_target_mean", "mean"),
                ("analyst_target_median", "median"),
                ("analyst_target_high", "high"),
            ):
                if metrics[key] is None:
                    metrics[key] = _clean_float(raw_targets.get(source_key))

    return metrics


def fetch_yfinance_eps_metrics(yf_ticker: Any, base_metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep each analyst field attached to its actual source period.

    Quote-level forward EPS has no demonstrated fiscal horizon. Only an
    explicit +1y row supplies next-year fields; +1q alone supplies next-quarter
    revenue. A current-year row or TTM value cannot substitute for either.
    """
    metrics: dict[str, Any] = empty_estimate_metrics()
    periods: dict[str, str] = {}

    def number(value):
        return None if isinstance(value, bool) else _finite_float(value)

    def put(key, value, period):
        value = number(value)
        if value is not None:
            metrics[key] = value
            periods[key] = period

    def comparable(left, right):
        if left is None or right is None:
            return False
        return all(_row_get(left, key) == _row_get(right, key) for key in ("currency", "methodology"))

    estimate = _safe_dataframe(lambda: yf_ticker.get_earnings_estimate())
    if estimate is None:
        estimate = _safe_dataframe(lambda: getattr(yf_ticker, "earnings_estimate", None))
    annual_row = _estimate_row(estimate, "+1y")
    current_row = _estimate_row(estimate, "0y")
    if annual_row is not None:
        put("next_fy_eps", _row_get(annual_row, "avg"), "NEXT_FY")
        current_eps = number(_row_get(current_row, "avg"))
        next_eps = number(_row_get(annual_row, "avg"))
        if comparable(annual_row, current_row) and current_eps is not None and current_eps > 0 and next_eps is not None:
            put("eps_growth_pct", round((next_eps-current_eps)/current_eps*100, 2), "NEXT_FY_VS_CURRENT_FY")

    trend = _safe_dataframe(lambda: yf_ticker.get_eps_trend())
    if trend is None:
        trend = _safe_dataframe(lambda: getattr(yf_ticker._analysis, "eps_trend", None))
    trend_row = _estimate_row(trend, "+1y")
    if trend_row is not None:
        current = number(_row_get(trend_row, "current"))
        ago_30 = number(_row_get(trend_row, "30daysAgo"))
        # Refuse conflicting current values rather than mix two snapshots.
        consistent = metrics["next_fy_eps"] is None or (current is not None and math.isclose(current, metrics["next_fy_eps"], abs_tol=1e-8))
        if consistent and current is not None and ago_30 not in (None, 0):
            put("fy1_eps_revision_30d", round((current-ago_30)/abs(ago_30)*100, 2), "NEXT_FY")
        if metrics["next_fy_eps"] is None:
            put("next_fy_eps", current, "NEXT_FY")

    revisions = _safe_dataframe(lambda: yf_ticker.get_eps_revisions())
    if revisions is None:
        revisions = _safe_dataframe(lambda: getattr(yf_ticker._analysis, "eps_revisions", None))
    revision_row = _estimate_row(revisions, "+1y")
    for key, column in (("fy1_eps_revision_up_30d", "upLast30days"), ("fy1_eps_revision_down_30d", "downLast30days")):
        count = number(_row_get(revision_row, column))
        if count is not None and count >= 0:
            put(key, count, "NEXT_FY")

    revenue = _safe_dataframe(lambda: getattr(yf_ticker, "revenue_estimate", None))
    if revenue is None:
        revenue = _safe_dataframe(lambda: yf_ticker.get_revenue_estimate())
    q_row = _estimate_row(revenue, "+1q")
    if q_row is not None:
        put("next_q_revenue", _row_get(q_row, "avg"), "NEXT_QUARTER")
        q_growth = number(_row_get(q_row, "growth"))
        if q_growth is not None:
            put("next_q_revenue_growth_pct", q_growth*100, "NEXT_QUARTER")
    annual_revenue = _estimate_row(revenue, "+1y")
    current_revenue = _estimate_row(revenue, "0y")
    if annual_revenue is not None:
        put("next_fy_revenue", _row_get(annual_revenue, "avg"), "NEXT_FY")
        next_value = number(_row_get(annual_revenue, "avg"))
        current_value = number(_row_get(current_revenue, "avg"))
        if comparable(annual_revenue, current_revenue) and next_value is not None and current_value is not None and current_value > 0:
            put("revenue_growth_pct", round((next_value-current_value)/current_value*100, 2), "NEXT_FY_VS_CURRENT_FY")

    post = fetch_yfinance_post_earnings_metrics(yf_ticker)
    metrics.update(post)
    for key, value in post.items():
        if value is not None:
            periods[key] = "LATEST_REPORTED_QUARTER"
    metrics["period_schema_version"] = PERIOD_SCHEMA_VERSION
    metrics["metric_periods"] = periods
    return metrics


def fetch_yfinance_post_earnings_metrics(yf_ticker: Any) -> dict[str, float | None]:
    metrics: dict[str, float | None] = {
        "latest_reported_eps": None,
        "latest_eps_estimate": None,
        "latest_eps_surprise_pct": None,
        "latest_reported_revenue": None,
        "latest_revenue_estimate": None,
        "latest_revenue_surprise_pct": None,
    }
    history = _safe_dataframe(lambda: yf_ticker.get_earnings_history())
    if history is None:
        history = _safe_dataframe(lambda: getattr(yf_ticker, "earnings_history", None))
    row = _latest_record(history)
    if row:
        metrics["latest_reported_eps"] = _first_float(row, ("epsActual", "reportedEPS", "Reported EPS", "actual"))
        reported_eps = metrics["latest_reported_eps"]
        metrics["latest_eps_estimate"] = _first_float(row, ("epsEstimate", "EPS Estimate", "estimate")) if reported_eps is not None else None
        surprise = _first_float(row, ("surprisePercent", "Surprise(%)", "epsSurprisePercent")) if reported_eps is not None else None
        if surprise is None:
            actual = metrics["latest_reported_eps"]
            estimate = metrics["latest_eps_estimate"]
            if actual is not None and estimate not in (None, 0):
                surprise = (actual - estimate) / abs(estimate) * 100.0
        metrics["latest_eps_surprise_pct"] = round(surprise, 2) if surprise is not None else None
        metrics["latest_reported_revenue"] = _first_float(row, ("reportedRevenue", "Reported Revenue", "revenueActual"))
        reported_revenue = metrics["latest_reported_revenue"]
        metrics["latest_revenue_estimate"] = _first_float(row, ("revenueEstimate", "Revenue Estimate", "revenueAverage")) if reported_revenue is not None else None
        revenue_surprise = _first_float(row, ("revenueSurprisePercent", "Revenue Surprise(%)", "revenueSurprisePct")) if reported_revenue is not None else None
        if revenue_surprise is None:
            actual_revenue = metrics["latest_reported_revenue"]
            estimate_revenue = metrics["latest_revenue_estimate"]
            if actual_revenue is not None and estimate_revenue not in (None, 0):
                revenue_surprise = (actual_revenue - estimate_revenue) / abs(estimate_revenue) * 100.0
        metrics["latest_revenue_surprise_pct"] = round(revenue_surprise, 2) if revenue_surprise is not None else None

    dates = _safe_dataframe(lambda: yf_ticker.get_earnings_dates(limit=4))
    if dates is None:
        dates = _safe_dataframe(lambda: getattr(yf_ticker, "earnings_dates", None))
    date_row = _latest_record(dates)
    date_actual = _first_float(date_row, ("Reported EPS", "reportedEPS", "epsActual")) if date_row else None
    if date_row and date_actual is not None and metrics["latest_reported_eps"] is None:
        # History dates identify fiscal quarters; earnings-date rows identify
        # announcements. Neither equal EPS nor equal calendar dates proves
        # that the APIs refer to the same quarter. Keep the EPS triplet from
        # one actual record instead of filling missing history values from a
        # possibly different earnings announcement.
        metrics["latest_reported_eps"] = date_actual
        estimate = _first_float(date_row, ("EPS Estimate", "epsEstimate"))
        metrics["latest_eps_estimate"] = estimate
        surprise = _first_float(date_row, ("Surprise(%)", "surprisePercent"))
        if surprise is None and estimate not in (None, 0):
            surprise = (date_actual-estimate) / abs(estimate) * 100.0
        metrics["latest_eps_surprise_pct"] = round(surprise, 2) if surprise is not None else None

    return metrics


def _latest_record(df: Any | None) -> dict[str, Any] | None:
    if df is None:
        return None
    try:
        records = df.reset_index().to_dict("records")
    except Exception:
        return None
    if not records:
        return None
    today = datetime.now(timezone.utc).date()

    def sort_key(row: dict[str, Any]) -> tuple[int, date]:
        for key in ("quarter", "date", "Earnings Date", "index"):
            parsed = coerce_date(row.get(key))
            if parsed is not None:
                return (0 if parsed <= today else 1, parsed)
        return (2, date.min)

    past = [row for row in records if sort_key(row)[0] == 0]
    if past:
        return sorted(past, key=lambda row: sort_key(row)[1], reverse=True)[0]
    return None


def _first_float(row: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = _clean_float(row.get(key))
        if value is not None:
            return value
    return None


def _safe_dataframe(fetcher: Any) -> Any | None:
    try:
        df = fetcher()
    except Exception:
        return None
    if df is None:
        return None
    if hasattr(df, "empty") and df.empty:
        return None
    return df


def _estimate_row(df: Any, label: str) -> Any | None:
    try:
        if label in df.index:
            if sum(value == label for value in df.index) != 1:
                return None
            return df.loc[label]
    except Exception:
        return None
    return None


def _row_get(row: Any, key: str) -> Any:
    try:
        return row.get(key)
    except AttributeError:
        return None


def _clean_float(value: Any) -> float | None:
    if isinstance(value, Real) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            return None
        return float(value)
    return None


def get_yfinance_info(symbol: str) -> dict[str, Any]:
    yf_ticker = yf.Ticker(symbol)
    try:
        info = yf_ticker.get_info()
    except Exception:
        info = getattr(yf_ticker, "info", {}) or {}
    return info or {}


def normalize_yfinance_metrics(info: dict[str, Any]) -> dict[str, Any]:
    metrics = {metric: info.get(field) for metric, field in YFINANCE_FIELD_MAP.items()}
    if metrics["peg_ratio"] is None:
        metrics["peg_ratio"] = info.get("pegRatio")
    if metrics.get("last_close") is None:
        # Some symbols (delisted, halted, foreign) don't expose regularMarketPrice;
        # fall back through the chain.
        metrics["last_close"] = info.get("previousClose") or info.get("currentPrice")
    if metrics.get("previous_close") is None:
        metrics["previous_close"] = info.get("previousClose")
    metrics = {key: _clean_metric(value) for key, value in metrics.items()}
    # Quote-level forward fields do not establish a fiscal/rolling horizon.
    # Explicit analysis tables or validated quarter periods supply forecasts.
    metrics["forward_eps"] = None
    metrics["forward_pe"] = None
    metrics["period_schema_version"] = PERIOD_SCHEMA_VERSION
    metrics["metric_periods"] = {
        key: "TTM" for key in ("ttm_eps", "trailing_pe")
        if _finite_float(metrics.get(key)) is not None
    }
    return metrics


def _clean_metric(value: Any) -> Any:
    if isinstance(value, bool) or (isinstance(value, Real) and not math.isfinite(float(value))):
        return None
    return value


def fetch_yfinance_earnings_date(ticker: TickerConfig) -> EarningsDate:
    """Fetch the earnings calendar under the shared Yahoo request gate."""
    with yfinance_request_gate():
        return _fetch_yfinance_earnings_date(ticker)


def _fetch_yfinance_earnings_date(ticker: TickerConfig) -> EarningsDate:
    retrieved_at = datetime.now(timezone.utc)
    yf_ticker = yf.Ticker(ticker.symbol)
    earnings_date = None
    time_of_day = "unknown"

    try:
        calendar = yf_ticker.calendar
    except Exception:
        calendar = None

    earnings_date = extract_earnings_date(calendar)
    return EarningsDate(
        ticker=ticker.symbol,
        company_name=ticker.company_name,
        earnings_date=earnings_date,
        time_of_day=time_of_day,
        fiscal_quarter=None,
        fiscal_year=None,
        eps_estimate=None,
        revenue_estimate=None,
        source="yfinance",
        source_retrieved_at=retrieved_at,
    )


def extract_earnings_date(calendar: Any) -> date | None:
    if calendar is None:
        return None

    if isinstance(calendar, dict):
        value = calendar.get("Earnings Date") or calendar.get("EarningsDate")
        if isinstance(value, (list, tuple)):
            dates = {coerce_date(candidate) for candidate in value}
            dates.discard(None)
            # Yahoo may return the endpoints of an estimated range. Taking
            # its first element fabricates a single confirmed reporting day.
            return next(iter(dates)) if len(dates) == 1 else None
        return coerce_date(value)

    try:
        if hasattr(calendar, "loc") and "Earnings Date" in calendar.index:
            values = calendar.loc["Earnings Date"].dropna().tolist()
            return extract_earnings_date({"Earnings Date": values})
    except Exception:
        return None

    return None


def coerce_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, (list, tuple)) and value:
        return coerce_date(value[0])
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def format_metric_value(value: Any) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, float) and math.isnan(value):
        return "N/A"
    if isinstance(value, (int, float)):
        if abs(value) >= 1_000_000_000_000:
            return f"{value / 1_000_000_000_000:.2f}T"
        if abs(value) >= 1_000_000_000:
            return f"{value / 1_000_000_000:.2f}B"
        if abs(value) >= 1_000_000:
            return f"{value / 1_000_000:.2f}M"
        return f"{value:.2f}"
    return str(value)
