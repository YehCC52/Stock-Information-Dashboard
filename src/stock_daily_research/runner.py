from __future__ import annotations

import logging
import socket
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import pandas as pd
import requests

from .config import load_config
from .local_auth import get_or_create_local_api_token
from .macro import OfficialMacroCalendarProvider
from .market_context import fetch_market_context
from .market_sentiment import fetch_market_sentiment
from .models import (
    DailyReport,
    TaiwanMarketStockSnapshot,
    TickerConfig,
    TickerReport,
    TickerResearchState,
    ValuationSnapshot,
    XSignal,
)
from .news import GoogleNewsRssProvider
from .notify import build_daily_summary, build_telegram_notifier
from .premarket import fetch_overnight_premarket
from .taiwan_market import MARKET_HISTORY_SESSIONS, TaiwanMarketDataProvider
from .earnings import schedule_is_fresh
from .taifex import TaifexInstitutionalProvider
from .report import (
    derive_portfolio_weights,
    holding_currencies,
    report_output_dir,
    right_side_check,
    right_side_execution_plan,
    score_history_snapshot,
    write_report,
)
from .storage import (
    export_research_state_file,
    import_research_state_file,
    init_db,
    load_fresh_valuation_snapshot,
    load_latest_valuation_metrics,
    load_latest_provenanced_valuation_metrics,
    load_latest_valuation_snapshot,
    load_latest_earnings_schedule,
    save_earnings,
    load_post_earnings_reviews,
    load_report_dates,
    load_fresh_taiwan_futures_positions,
    load_fresh_taiwan_institutional_market,
    load_fresh_taiwan_market_overview,
    load_fresh_taiwan_market_pulse,
    load_fresh_taiwan_market_stocks,
    load_latest_taiwan_futures_positions,
    load_latest_taiwan_institutional_market,
    load_latest_taiwan_market_overview,
    load_latest_taiwan_market_pulse,
    load_latest_taiwan_market_stocks,
    load_ticker_history,
    load_ticker_research_states,
    load_trade_journal_entries,
    save_report,
    save_report_run,
)
from .valuation import (
    COINBASE_CRYPTO_PRICE_SOURCE,
    NASDAQ_US_FUNDAMENTALS_SOURCE,
    NASDAQ_US_PRICE_SOURCE,
    TECHNICAL_HISTORY_VERSION,
    YAHOO_CHART_PRICE_SOURCE,
    empty_analyst_target_metrics,
    empty_estimate_metrics,
    empty_technical_indicators,
    fetch_coinbase_crypto_price_valuation,
    fetch_nasdaq_earnings_date,
    EarningsCalendarUnavailable,
    fetch_nasdaq_us_fundamentals,
    fetch_nasdaq_us_price_valuation,
    fetch_yfinance_earnings_date,
    fetch_yfinance_valuation,
    fetch_yahoo_chart_price_valuation,
    normalize_yfinance_metrics,
    technical_indicators_from_history,
)
from .x_signals import load_manual_x_signals


logger = logging.getLogger(__name__)

DEFAULT_FETCH_WORKERS = 6
VALUATION_CACHE_TTL_HOURS = 4
# A last-known-good valuation can bridge a short provider interruption, but a
# daily decision report must never present a weeks-old close as today's price.
# Count completed expected sessions instead of raw calendar days. A Taiwan
# holiday followed by a weekend can leave the last legitimate close five
# calendar days behind even though only one or two sessions need review.
VALUATION_FALLBACK_MAX_AGE_SESSIONS = 4
# Verified against the official exchange calendars.  These local dates keep
# the integrity gate usable when the calendar endpoint is itself unreachable.
# TWSE: https://www.twse.com.tw/zh/trading/holiday.html
# NYSE: https://www.nyse.com/trade/hours-calendars
_TAIWAN_MARKET_HOLIDAYS = frozenset(
    {
        date(2026, 9, 25),
        date(2026, 9, 28),
        date(2026, 10, 9),
        date(2026, 10, 26),
        date(2026, 12, 25),
    }
)
_US_MARKET_HOLIDAYS = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
    }
)
TAIWAN_OFFICIAL_PRICE_SOURCE = "TWSE/TPEx 官方收盤資料（台股價格備援）"
_PRICE_ONLY_FALLBACK_SOURCES = frozenset(
    {
        NASDAQ_US_PRICE_SOURCE,
        TAIWAN_OFFICIAL_PRICE_SOURCE,
        COINBASE_CRYPTO_PRICE_SOURCE,
        YAHOO_CHART_PRICE_SOURCE,
    }
)
# Reported fundamentals can change less frequently than a closing price, but a
# daily decision report must not carry an old provider snapshot for more than
# one reporting month.  This keeps an interrupted source from leaving values
# such as market cap, EV multiples, or P/S visibly dated for weeks.
FUNDAMENTAL_FALLBACK_MAX_AGE_DAYS = 28
# Analyst forecasts and forward multiples react faster than reported
# fundamentals.  Do not retain a month-old estimate merely to avoid an N/A
# cell when the live providers do not currently expose a complete forecast.
FORECAST_FALLBACK_MAX_AGE_DAYS = 21
_FUNDAMENTAL_METRIC_KEYS = frozenset(
    {
        "market_cap",
        "enterprise_value",
        "trailing_pe",
        "forward_pe",
        "ttm_eps",
        "forward_eps",
        "analyst_target_low",
        "analyst_target_mean",
        "analyst_target_median",
        "analyst_target_high",
        "analyst_opinion_count",
        "peg_ratio",
        "price_to_sales",
        "price_to_book",
        "ev_to_revenue",
        "ev_to_ebitda",
        "sector",
        "industry",
        "next_fy_eps",
        "eps_growth_pct",
        "fy1_eps_revision_30d",
        "fy1_eps_revision_up_30d",
        "fy1_eps_revision_down_30d",
        "next_q_revenue",
        "next_q_revenue_growth_pct",
        "next_fy_revenue",
        "revenue_growth_pct",
        "fy1_revenue_revision_30d",
        "next_q_revenue_revision_30d",
        "latest_reported_eps",
        "latest_eps_estimate",
        "latest_eps_surprise_pct",
        "latest_reported_revenue",
        "latest_revenue_estimate",
        "latest_revenue_surprise_pct",
    }
)
_FORECAST_FALLBACK_METRIC_KEYS = frozenset(
    {
        "forward_pe",
        "forward_eps",
        "analyst_target_low",
        "analyst_target_mean",
        "analyst_target_median",
        "analyst_target_high",
        "analyst_opinion_count",
        "next_fy_eps",
        "eps_growth_pct",
        "fy1_eps_revision_30d",
        "fy1_eps_revision_up_30d",
        "fy1_eps_revision_down_30d",
        "next_q_revenue",
        "next_q_revenue_growth_pct",
        "next_fy_revenue",
        "revenue_growth_pct",
        "fy1_revenue_revision_30d",
        "next_q_revenue_revision_30d",
        "latest_eps_estimate",
        "latest_eps_surprise_pct",
        "latest_revenue_estimate",
        "latest_revenue_surprise_pct",
    }
)
_VALUATION_MAX_RETRIES = 3
_YAHOO_FINANCE_DNS_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_YAHOO_FINANCE_HEALTH_URL = "https://query1.finance.yahoo.com/v8/finance/chart/SPY"
_YAHOO_FINANCE_HEALTH_TIMEOUT_SECONDS = 4
_NASDAQ_FINANCE_DNS_HOST = "api.nasdaq.com"
_NASDAQ_FINANCE_HEALTH_URL = "https://api.nasdaq.com/api/quote/SPY/summary"
_NASDAQ_FINANCE_HEALTH_TIMEOUT_SECONDS = 4
_NASDAQ_FINANCE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "User-Agent": "Mozilla/5.0 (compatible; StockDailyResearch/1.0)",
}


def _yahoo_finance_available() -> bool:
    """Check Yahoo once before scheduling a report-wide request burst.

    DNS resolution alone does not prove that Yahoo's chart and quote endpoints
    are reachable. A single bounded health request prevents one connection or
    rate-limit failure from multiplying into dozens of slow ticker requests.
    """
    dns_available = False
    for host in _YAHOO_FINANCE_DNS_HOSTS:
        try:
            socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            dns_available = True
            break
        except socket.gaierror:
            continue
    if not dns_available:
        return False
    try:
        response = requests.get(
            _YAHOO_FINANCE_HEALTH_URL,
            params={"range": "5d", "interval": "1d"},
            timeout=_YAHOO_FINANCE_HEALTH_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        logger.info("Yahoo Finance health check failed", exc_info=True)
        return False
    return response.status_code == 200


def _nasdaq_finance_available() -> bool:
    """Check Nasdaq independently so a Yahoo outage cannot disable it."""
    try:
        socket.getaddrinfo(_NASDAQ_FINANCE_DNS_HOST, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    try:
        response = requests.get(
            _NASDAQ_FINANCE_HEALTH_URL,
            params={"assetclass": "stocks"},
            headers=_NASDAQ_FINANCE_HEADERS,
            timeout=_NASDAQ_FINANCE_HEALTH_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        logger.info("Nasdaq public data health check failed", exc_info=True)
        return False
    return response.status_code == 200


def _compact_global_warnings(warnings: list[str]) -> list[str]:
    """Turn a single upstream outage into one actionable report warning.

    Detailed exceptions stay in the local log. The dashboard must not repeat a
    Yahoo or Taiwan official-data outage once for every dependent metric.
    """
    market_snapshot_markers = (
        "momentum unavailable",
        "vix level unavailable",
        "credit appetite unavailable",
        "market sentiment proxy fell back",
        "rate snapshot unavailable",
        "breadth unavailable",
        "benchmark history unavailable",
        "fx rate unavailable",
        "premarket snapshot unavailable",
    )
    taiwan_markers = (
        "twse ",
        "tpex ",
        "taiwan institutional",
        "taiwan margin",
        "taiwan futures",
        "taifex ",
    )
    market_count = 0
    taiwan_count = 0
    remaining: list[str] = []
    for warning in warnings:
        lowered = warning.lower()
        if any(marker in lowered for marker in market_snapshot_markers):
            market_count += 1
        elif (
            "nameresolutionerror" in lowered
            or (
                "unavailable" in lowered
                and any(marker in lowered for marker in taiwan_markers)
            )
        ):
            taiwan_count += 1
        elif warning not in remaining:
            remaining.append(warning)

    summary: list[str] = []
    if market_count:
        summary.append(
            f"Yahoo Finance 全域快照暫時無法取得（{market_count} 項）；"
            "個股將優先顯示最近有效快取。"
        )
    if taiwan_count:
        summary.append(
            f"台灣官方資料來源暫時無法取得（{taiwan_count} 項）；"
            "已保留最近有效快取，詳細錯誤請見執行日誌。"
        )
    return [*summary, *remaining]


def _report_integrity_findings(
    ticker_reports: list[TickerReport],
    report_date: date,
) -> tuple[list[str], list[str]]:
    """Audit market-wide coverage before a current report is published.

    A provider outage that blanks an entire market is materially different
    from one legitimately unavailable technical or analyst field. Only price
    coverage can block publication: a decision report with dated prices and a
    clearly marked unavailable RSI is safer than no report at all.
    """
    warnings: list[str] = []
    blockers: list[str] = []
    by_market: dict[str, list[TickerReport]] = defaultdict(list)
    for item in ticker_reports:
        bucket = "taiwan" if item.ticker.market in {"twse", "tpex"} else item.ticker.market
        by_market[bucket].append(item)

    for market, items in sorted(by_market.items()):
        if len(items) < 5:
            continue
        label = "台股" if market == "taiwan" else market.upper()
        priced = [
            item for item in items
            if item.valuation is not None
            and _metric_number(item.valuation.metrics.get("last_close")) is not None
        ]
        technical = [
            item for item in items
            if item.valuation is not None
            and _metric_number(item.valuation.metrics.get("rsi_14")) is not None
        ]
        companies = [item for item in items if item.ticker.has_fundamentals]
        capitalized = [
            item for item in companies
            if item.valuation is not None
            and _metric_number(item.valuation.metrics.get("market_cap")) is not None
        ]
        eps_covered = [
            item for item in companies
            if item.valuation is not None
            and any(
                _metric_number(item.valuation.metrics.get(key)) is not None
                for key in ("ttm_eps", "forward_eps")
            )
        ]
        target_covered = [
            item for item in companies
            if item.valuation is not None
            and any(
                _metric_number(item.valuation.metrics.get(key)) is not None
                for key in ("analyst_target_mean", "analyst_target_median")
            )
        ]

        price_pct = len(priced) / len(items)
        technical_pct = len(technical) / len(items)
        cap_pct = len(capitalized) / len(companies) if companies else 1.0
        coverage_parts = [
            f"價格 {len(priced)}/{len(items)}",
            f"RSI {len(technical)}/{len(items)}",
            f"市值 {len(capitalized)}/{len(companies)}",
        ]
        if market == "us" and companies:
            coverage_parts.extend(
                (
                    f"EPS {len(eps_covered)}/{len(companies)}",
                    f"分析師目標 {len(target_covered)}/{len(companies)}",
                )
            )
        warnings.append(f"資料完整性檢查 {label}：{'、'.join(coverage_parts)}。")
        if price_pct < 0.90:
            blockers.append(f"{label}價格覆蓋率僅 {price_pct:.0%}")
        if technical_pct < 0.80:
            warnings.append(
                f"資料完整性檢查 {label}：RSI 覆蓋率僅 {technical_pct:.0%}；"
                "價格資料已足，報表照常發布，缺少的技術指標保留 N/A 並於下次更新重試。"
            )
        if companies and cap_pct < 0.80:
            # Market cap is a fundamental dimension, not a price-safety
            # dimension.  If price and RSI coverage are healthy, publish the
            # report with an explicit N/A warning instead of withholding the
            # entire day because a newly added ticker has no issued-share or
            # valuation snapshot yet.  Never coerce the missing value to zero.
            warnings.append(
                f"資料完整性檢查 {label}：公司市值覆蓋率僅 {cap_pct:.0%}；"
                "缺少的基本面欄位保留 N/A，待官方估值資料可用後補齊。"
            )
        if market == "us" and companies:
            eps_pct = len(eps_covered) / len(companies)
            target_pct = len(target_covered) / len(companies)
            if eps_pct < 0.80:
                warnings.append(
                    f"資料完整性檢查 US：EPS 覆蓋率僅 {eps_pct:.0%}；"
                    "缺值保留 N/A，背景排程後續會重試資料來源。"
                )
            if target_pct < 0.50:
                warnings.append(
                    f"資料完整性檢查 US：分析師目標覆蓋率僅 {target_pct:.0%}；"
                    "缺值保留 N/A，背景排程後續會重試資料來源。"
                )

        stale = []
        for item in priced:
            try:
                price_date = _valuation_price_date(item.valuation)
            except ValueError:
                stale.append(item.ticker.symbol)
                continue
            if (
                _completed_market_sessions_between(
                    price_date,
                    report_date,
                    market=item.ticker.market,
                )
                > VALUATION_FALLBACK_MAX_AGE_SESSIONS
            ):
                stale.append(item.ticker.symbol)
        if stale:
            blockers.append(f"{label}有 {len(stale)} 檔價格超過允許時效")

    return warnings, blockers


def _completed_market_sessions_between(
    price_date: date,
    report_date: date,
    *,
    market: str,
) -> int:
    """Count completed expected sessions after a close and before a report.

    Daily reports run in the morning, so the report date's own session has not
    completed yet. US and Taiwan use weekdays minus verified exchange holidays;
    crypto trades daily.
    """
    if price_date >= report_date:
        return 0
    cursor = price_date + timedelta(days=1)
    sessions = 0
    holidays = (
        _TAIWAN_MARKET_HOLIDAYS
        if market in {"twse", "tpex"}
        else _US_MARKET_HOLIDAYS
        if market == "us"
        else frozenset()
    )
    while cursor < report_date:
        if market == "crypto" or (cursor.weekday() < 5 and cursor not in holidays):
            sessions += 1
        cursor += timedelta(days=1)
    return sessions


def _right_side_history_status(
    check: dict[str, object],
    execution: dict[str, object] | None,
) -> str:
    """Persist only fully executable setups as ready validation signals."""
    check_status = str(check.get("status", ""))
    if not execution:
        return check_status
    execution_status = str(execution.get("status", ""))
    if execution_status == "ready":
        return "Right-side ready"
    if check_status == "Right-side ready":
        return "Execution blocked" if execution_status == "blocked" else "Execution watch"
    return check_status


def run_daily(
    config_path: str | Path,
    report_date: date | None = None,
    output_dir: str | Path = "reports",
    db_path: str | Path = "data/stock_daily.sqlite3",
    fetch_news: bool = True,
    fetch_valuation: bool = True,
    fetch_macro: bool = True,
    fetch_taiwan_data: bool = True,
    notify_telegram: bool = False,
    max_workers: int = DEFAULT_FETCH_WORKERS,
    progress: bool = True,
    import_research_state_path: str | Path | None = None,
    export_research_state_path: str | Path | None = None,
    history_days: int = 30,
    offline: bool = False,
    strict_integrity: bool = False,
) -> DailyReport:
    load_dotenv()
    config = load_config(config_path)
    zone = ZoneInfo(config.settings.report_timezone)
    generated_at = datetime.now(zone)
    actual_report_date = report_date or generated_at.date()
    is_current_report = (
        report_date is None or actual_report_date == generated_at.date()
    )
    if is_current_report:
        news_as_of = generated_at.astimezone(timezone.utc)
    else:
        next_report_midnight = datetime.combine(
            actual_report_date + timedelta(days=1),
            datetime.min.time(),
            tzinfo=zone,
        )
        news_as_of = next_report_midnight.astimezone(timezone.utc) - timedelta(microseconds=1)
    ticker_symbols = [ticker.symbol for ticker in config.tickers]

    global_warnings: list[str] = []
    if offline:
        global_warnings.append(
            "離線備援模式：未呼叫外部資料來源；價格、技術與事件資料均沿用有日期的最近有效快取。"
        )
    if config.settings.x_signals.mode != "manual":
        global_warnings.append("X API automation is disabled in this MVP to avoid paid/usage-billed API calls.")
    if not fetch_news:
        global_warnings.append("News fetching skipped by --no-news.")
    if not fetch_valuation:
        global_warnings.append("Valuation and earnings fetching skipped by --no-valuation.")
    if not fetch_macro:
        global_warnings.append("Macro calendar fetching skipped by --no-macro.")
    if not fetch_taiwan_data:
        global_warnings.append(
            "Taiwan revenue, institutional-flow, futures-position, and "
            "market-margin data fetching skipped by --no-taiwan-data."
        )

    market_sentiment = None
    market_context = None
    premarket = None
    taiwan_market_overview = None
    taiwan_institutional_market = []
    taiwan_futures_positions = []
    taiwan_market_pulse = []
    taiwan_market_stocks = []
    taiwan_official_valuations: dict[str, ValuationSnapshot] = {}
    yahoo_finance_available = (
        fetch_valuation and not offline and _yahoo_finance_available()
    )
    nasdaq_finance_available = (
        fetch_valuation and not offline and _nasdaq_finance_available()
    )
    if fetch_valuation and not yahoo_finance_available and not offline:
        global_warnings.append(
            "Yahoo Finance 連線或暫時限流；已略過本次即時全域、估值與盤前更新，"
            "個股將優先顯示最近有效快取。"
        )
    elif fetch_valuation and not offline and is_current_report:
        try:
            market_sentiment = fetch_market_sentiment()
            global_warnings.extend(market_sentiment.warnings)
        except Exception as exc:
            logger.warning("Market sentiment fetch failed", exc_info=True)
            global_warnings.append(f"Market sentiment fetch failed: {exc}")
        try:
            market_context = fetch_market_context()
            global_warnings.extend(market_context.warnings)
        except Exception as exc:
            logger.warning("Market context fetch failed", exc_info=True)
            global_warnings.append(f"Market context fetch failed: {exc}")
        try:
            premarket = fetch_overnight_premarket(config.tickers, max_workers=max(1, max_workers))
            global_warnings.extend(premarket.warnings)
        except Exception as exc:
            logger.warning("Premarket snapshot fetch failed", exc_info=True)
            global_warnings.append(f"Premarket snapshot fetch failed: {exc}")
    elif not fetch_valuation:
        global_warnings.append("Market sentiment skipped because valuation fetching is disabled.")
    if fetch_valuation and not offline and not nasdaq_finance_available:
        global_warnings.append(
            "Nasdaq 公開資料連線暫時不可用；已略過本次 Nasdaq 價格、基本面與財報日曆更新，"
            "個股將使用保留原始日期的最近有效快取。"
        )

    telegram_notifier = None
    should_notify_telegram = notify_telegram or config.settings.notifications.telegram.enabled
    if should_notify_telegram:
        telegram_notifier = build_telegram_notifier(
            disable_web_page_preview=config.settings.notifications.telegram.disable_web_page_preview
        )
        if telegram_notifier is None:
            global_warnings.append("Telegram notification skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing.")

    with closing(init_db(db_path)) as conn:
        if import_research_state_path:
            import_research_state_file(conn, import_research_state_path)
        research_states = load_ticker_research_states(conn, ticker_symbols)
        research_states = _apply_plan_defaults(research_states, config.tickers)
        tickers = _apply_position_overrides(config.tickers, research_states)
        post_earnings_reviews = load_post_earnings_reviews(conn, ticker_symbols)
        trade_journal = load_trade_journal_entries(conn, ticker_symbols)
        if len(holding_currencies(tickers)) > 1:
            global_warnings.append("Mixed-currency holdings detected; combined unrealized P/L is intentionally hidden.")

        news_provider = GoogleNewsRssProvider()
        manual_x_signals = load_manual_x_signals(config.settings.x_signals.manual_file, tickers)
        if not is_current_report:
            manual_x_signals = [
                signal
                for signal in manual_x_signals
                if signal.created_at is not None
                and signal.created_at.astimezone(zone).date() <= actual_report_date
            ]
        signals_by_ticker: dict[str, list[XSignal]] = defaultdict(list)
        for signal in manual_x_signals:
            signals_by_ticker[signal.ticker].append(signal)

        prefetched_valuations: dict[str, object] = {}
        if fetch_valuation and is_current_report:
            for tc in tickers:
                cached = load_fresh_valuation_snapshot(
                    conn, tc.symbol, max_age_hours=VALUATION_CACHE_TTL_HOURS
                )
                if (
                    cached is not None
                    and cached.source not in _PRICE_ONLY_FALLBACK_SOURCES
                    and cached.metrics.get("technical_history_version") == TECHNICAL_HISTORY_VERSION
                    and "analyst_target_median" in cached.metrics
                    and isinstance(cached.metrics.get("chart_close_60"), list)
                    and len(cached.metrics["chart_close_60"]) >= 2
                ):
                    prefetched_valuations[tc.symbol] = cached

        # Gate each provider independently.  A Yahoo outage must not disable
        # Nasdaq fundamentals, while a failed Nasdaq health check must not fan
        # out into one slow request per US ticker.
        allow_live_yahoo_current_data = (
            fetch_valuation
            and not offline
            and yahoo_finance_available
            and is_current_report
        )
        allow_live_nasdaq_current_data = (
            fetch_valuation
            and not offline
            and nasdaq_finance_available
            and is_current_report
        )
        ticker_reports = _fetch_all_tickers(
            tickers,
            news_provider=news_provider,
            signals_by_ticker=signals_by_ticker,
            fetch_news=fetch_news and not offline,
            fetch_valuation=yahoo_finance_available and is_current_report,
            fetch_nasdaq_price_fallback=nasdaq_finance_available,
            fetch_coinbase_crypto_price_fallback=fetch_valuation and not offline,
            # A Yahoo health failure already covers the chart endpoint; do
            # not retry it once per Taiwan ticker before using the official
            # TWSE/TPEx fallback below.
            fetch_yahoo_chart_price_fallback=yahoo_finance_available,
            fetch_nasdaq_fundamental_fallback=allow_live_nasdaq_current_data,
            fetch_earnings_calendar=allow_live_yahoo_current_data,
            fetch_nasdaq_earnings_calendar=allow_live_nasdaq_current_data,
            price_fallback_as_of=actual_report_date,
            news_as_of=news_as_of,
            lookback_days=config.settings.news.lookback_days,
            max_articles=config.settings.news.max_articles_per_ticker,
            max_workers=max(1, max_workers),
            progress=progress,
            prefetched_valuations=prefetched_valuations,
        )
        if allow_live_nasdaq_current_data:
            ticker_reports = _retry_missing_us_fundamentals(
                ticker_reports,
                max_workers=max_workers,
            )
        if offline and fetch_taiwan_data:
            has_taiwan_tickers = any(
                ticker.market in {"twse", "tpex"} for ticker in tickers
            )
            if has_taiwan_tickers:
                taiwan_market_overview = load_latest_taiwan_market_overview(
                    conn,
                    before_or_on=actual_report_date,
                )
                taiwan_institutional_market = load_latest_taiwan_institutional_market(
                    conn,
                    before_or_on=actual_report_date,
                )
                taiwan_futures_positions = load_latest_taiwan_futures_positions(
                    conn,
                    before_or_on=actual_report_date,
                    session_limit=5,
                )
                taiwan_market_pulse = load_latest_taiwan_market_pulse(
                    conn,
                    before_or_on=actual_report_date,
                    session_limit=MARKET_HISTORY_SESSIONS,
                )
                taiwan_market_stocks = load_latest_taiwan_market_stocks(
                    conn,
                    before_or_on=actual_report_date,
                    session_limit=MARKET_HISTORY_SESSIONS,
                )

        if fetch_taiwan_data and not offline:
            has_taiwan_tickers = any(ticker.market in {"twse", "tpex"} for ticker in tickers)
            if has_taiwan_tickers:
                fresh_taiwan_overview = load_fresh_taiwan_market_overview(
                    conn,
                    before_or_on=actual_report_date,
                    max_age_hours=VALUATION_CACHE_TTL_HOURS,
                )
                fresh_taiwan_institutional = load_fresh_taiwan_institutional_market(
                    conn,
                    before_or_on=actual_report_date,
                    max_age_hours=VALUATION_CACHE_TTL_HOURS,
                )
                fresh_taiwan_futures = load_fresh_taiwan_futures_positions(
                    conn,
                    before_or_on=actual_report_date,
                    max_age_hours=VALUATION_CACHE_TTL_HOURS,
                    session_limit=5,
                )
                taiwan_market_overview = fresh_taiwan_overview
                fresh_taiwan_market_pulse = load_fresh_taiwan_market_pulse(
                    conn,
                    before_or_on=actual_report_date,
                    max_age_hours=VALUATION_CACHE_TTL_HOURS,
                    session_limit=MARKET_HISTORY_SESSIONS,
                )
                fresh_taiwan_market_stocks = load_fresh_taiwan_market_stocks(
                    conn,
                    before_or_on=actual_report_date,
                    max_age_hours=VALUATION_CACHE_TTL_HOURS,
                    session_limit=MARKET_HISTORY_SESSIONS,
                )
                expected_taiwan_markets = {
                    ticker.market
                    for ticker in tickers
                    if ticker.market in {"twse", "tpex"}
                }
                taiwan_institutional_market = fresh_taiwan_institutional
                taiwan_futures_positions = fresh_taiwan_futures
                taiwan_market_pulse = fresh_taiwan_market_pulse
                taiwan_market_stocks = fresh_taiwan_market_stocks

                try:
                    taiwan_result = TaiwanMarketDataProvider(
                        include_current_disclosures=is_current_report,
                        include_market_overview=fresh_taiwan_overview is None,
                        include_institutional_market=(
                            len({item.market for item in fresh_taiwan_institutional}) < 2
                        ),
                        include_market_pulse=not (
                            fresh_taiwan_market_pulse
                            and fresh_taiwan_market_stocks
                            and expected_taiwan_markets <= {
                                item.market for item in fresh_taiwan_market_pulse
                            }
                        ),
                    ).fetch(tickers, actual_report_date)
                    global_warnings.extend(taiwan_result.warnings)
                    taiwan_official_valuations = taiwan_result.valuations
                    taiwan_market_overview = (
                        taiwan_result.overview or fresh_taiwan_overview
                    )
                    institutional_by_market = {
                        item.market: item for item in fresh_taiwan_institutional
                    }
                    institutional_by_market.update({
                        item.market: item
                        for item in taiwan_result.institutional_market
                    })
                    taiwan_institutional_market = list(
                        institutional_by_market.values()
                    )
                    pulse_by_key = {
                        (item.as_of_date, item.market): item
                        for item in fresh_taiwan_market_pulse
                    }
                    pulse_by_key.update({
                        (item.as_of_date, item.market): item
                        for item in taiwan_result.market_pulse
                    })
                    taiwan_market_pulse = list(pulse_by_key.values())
                    stock_by_key = {
                        (item.as_of_date, item.market, item.symbol): item
                        for item in fresh_taiwan_market_stocks
                    }
                    stock_by_key.update({
                        (item.as_of_date, item.market, item.symbol): item
                        for item in taiwan_result.market_stocks
                    })
                    taiwan_market_stocks = list(stock_by_key.values())
                    ticker_reports = [
                        replace(
                            item,
                            taiwan_market=taiwan_result.snapshots.get(
                                item.ticker.symbol
                            ),
                        )
                        for item in ticker_reports
                    ]
                except Exception as exc:
                    logger.warning("Taiwan market data fetch failed", exc_info=True)
                    global_warnings.append(
                        "台灣官方資料來源暫時無法取得；已保留最近有效快取，"
                        "詳細錯誤請見執行日誌。"
                    )

                if taiwan_market_overview is None:
                    fallback_overview = load_latest_taiwan_market_overview(
                        conn,
                        before_or_on=actual_report_date,
                    )
                    if fallback_overview is not None:
                        taiwan_market_overview = fallback_overview
                        global_warnings.append(
                            "Taiwan margin maintenance fallback used from "
                            f"{fallback_overview.as_of_date.isoformat()}."
                        )

                if len({item.market for item in taiwan_institutional_market}) < 2:
                    fallback_market = load_latest_taiwan_institutional_market(
                        conn,
                        before_or_on=actual_report_date,
                    )
                    institutional_by_market = {
                        item.market: item for item in fallback_market
                    }
                    institutional_by_market.update({
                        item.market: item
                        for item in taiwan_institutional_market
                    })
                    taiwan_institutional_market = list(
                        institutional_by_market.values()
                    )

                pulse_markets = {item.market for item in taiwan_market_pulse}
                stock_markets = {item.market for item in taiwan_market_stocks}
                if not expected_taiwan_markets <= (pulse_markets & stock_markets):
                    fallback_pulse = load_latest_taiwan_market_pulse(
                        conn,
                        before_or_on=actual_report_date,
                        session_limit=MARKET_HISTORY_SESSIONS,
                    )
                    fallback_stocks = load_latest_taiwan_market_stocks(
                        conn,
                        before_or_on=actual_report_date,
                        session_limit=MARKET_HISTORY_SESSIONS,
                    )
                    pulse_by_key = {
                        (item.as_of_date, item.market): item
                        for item in fallback_pulse
                    }
                    pulse_by_key.update({
                        (item.as_of_date, item.market): item
                        for item in taiwan_market_pulse
                    })
                    taiwan_market_pulse = list(pulse_by_key.values())
                    stock_by_key = {
                        (item.as_of_date, item.market, item.symbol): item
                        for item in fallback_stocks
                    }
                    stock_by_key.update({
                        (item.as_of_date, item.market, item.symbol): item
                        for item in taiwan_market_stocks
                    })
                    taiwan_market_stocks = list(stock_by_key.values())

                future_dates = {
                    item.as_of_date
                    for item in fresh_taiwan_futures
                    if item.institution == "foreign"
                }
                if len(future_dates) < 5:
                    try:
                        taifex_result = TaifexInstitutionalProvider().fetch(
                            actual_report_date,
                            history_sessions=5,
                        )
                        global_warnings.extend(taifex_result.warnings)
                        positions_by_key = {
                            (item.as_of_date, item.contract_code, item.institution): item
                            for item in fresh_taiwan_futures
                        }
                        positions_by_key.update({
                            (item.as_of_date, item.contract_code, item.institution): item
                            for item in taifex_result.positions
                        })
                        taiwan_futures_positions = list(
                            positions_by_key.values()
                        )
                    except Exception as exc:
                        logger.warning(
                            "TAIFEX institutional-position fetch failed",
                            exc_info=True,
                        )
                        global_warnings.append(
                            f"TAIFEX institutional-position fetch failed: {exc}"
                        )

                if not taiwan_futures_positions:
                    taiwan_futures_positions = load_latest_taiwan_futures_positions(
                        conn,
                        before_or_on=actual_report_date,
                        session_limit=5,
                    )

        if fetch_valuation and taiwan_market_stocks:
            ticker_reports = _apply_taiwan_official_price_fallbacks(
                ticker_reports,
                taiwan_market_stocks,
                actual_report_date,
            )
        if fetch_valuation and taiwan_official_valuations:
            ticker_reports = _apply_taiwan_official_valuations(
                ticker_reports,
                taiwan_official_valuations,
            )

        economic_events = []
        if fetch_macro and not offline and is_current_report and config.settings.macro.enabled:
            macro_result = OfficialMacroCalendarProvider().fetch(
                report_date=actual_report_date,
                timezone_name=config.settings.report_timezone,
                days_back=config.settings.macro.days_back,
                days_ahead=config.settings.macro.days_ahead,
                manual_events=config.settings.macro.manual_events,
                cache_path=Path(db_path).parent / "macro_events_cache.json",
            )
            economic_events = macro_result.events
            global_warnings.extend(macro_result.warnings)

        if fetch_valuation:
            ticker_reports = _apply_valuation_fallbacks(conn, ticker_reports, actual_report_date)
            ticker_reports = _apply_fundamental_fallbacks(conn, ticker_reports, actual_report_date)
            ticker_reports = _apply_estimate_revision_history(conn, ticker_reports, actual_report_date)
            ticker_reports = _apply_earnings_fallbacks(
                conn, ticker_reports, actual_report_date,
                known_at=generated_at if is_current_report else None,
                timezone_name=config.settings.report_timezone,
            )
            integrity_warnings, integrity_blockers = _report_integrity_findings(
                ticker_reports,
                actual_report_date,
            )
            global_warnings.extend(integrity_warnings)
            if (is_current_report or strict_integrity) and integrity_blockers:
                raise RuntimeError(
                    "報表完整性檢查失敗，已停止發布以保留上一份有效報表："
                    + "；".join(integrity_blockers)
                )

        global_warnings = _compact_global_warnings(global_warnings)
        report_path = report_output_dir(output_dir, actual_report_date) / f"{actual_report_date.isoformat()}.html"
        preliminary_report = DailyReport(
            report_date=actual_report_date,
            generated_at=generated_at,
            ticker_reports=ticker_reports,
            warnings=list(global_warnings),
            economic_events=economic_events,
            market_sentiment=market_sentiment,
            market_context=market_context,
            premarket=premarket,
            taiwan_market_overview=taiwan_market_overview,
            taiwan_institutional_market=taiwan_institutional_market,
            taiwan_futures_positions=taiwan_futures_positions,
            taiwan_market_pulse=taiwan_market_pulse,
            taiwan_market_stocks=taiwan_market_stocks,
            research_states=research_states,
            post_earnings_reviews=post_earnings_reviews,
            trade_journal=trade_journal,
            settings=config.settings,
        )
        benchmarks = market_context.benchmark_returns if market_context else {}
        right_side_signals: dict[str, dict[str, object]] = {}
        score_snapshots: dict[str, dict[str, object]] = {}
        for item in ticker_reports:
            score_snapshots[item.ticker.symbol] = score_history_snapshot(
                item,
                actual_report_date,
                benchmarks,
            )
            check = right_side_check(
                item,
                benchmarks=benchmarks,
                portfolio=config.settings.portfolio,
            )
            if check is None:
                continue
            signal = dict(check)
            execution = right_side_execution_plan(preliminary_report, item)
            if execution:
                signal.update({
                    "status": _right_side_history_status(check, execution),
                    "entry_reference": execution.get("entry_reference"),
                    "invalidation": execution.get("invalidation"),
                    "risk_pct": execution.get("risk_pct"),
                })
            right_side_signals[item.ticker.symbol] = signal
        save_report(conn, preliminary_report)
        save_report_run(
            conn,
            preliminary_report,
            html_path=report_path,
            right_side_signals=right_side_signals,
            score_snapshots=score_snapshots,
        )
        ticker_history = load_ticker_history(
            conn,
            ticker_symbols,
            report_date=actual_report_date,
            history_days=max(7, history_days),
        )
        history_overview = {
            "history_days": max(7, history_days),
            "archive_dates": load_report_dates(conn, limit=max(history_days, 30)),
        }
        if export_research_state_path:
            export_research_state_file(conn, export_research_state_path)

    if telegram_notifier:
        try:
            telegram_notifier.send_message(build_daily_summary(preliminary_report, str(report_path)))
        except Exception as exc:
            logger.warning("Telegram notification failed", exc_info=True)
            global_warnings.append(f"Telegram notification failed: {exc}")

    global_warnings = _compact_global_warnings(global_warnings)

    report = DailyReport(
        report_date=actual_report_date,
        generated_at=generated_at,
        ticker_reports=ticker_reports,
        warnings=global_warnings,
        economic_events=economic_events,
        market_sentiment=market_sentiment,
        market_context=market_context,
        premarket=premarket,
        taiwan_market_overview=taiwan_market_overview,
        taiwan_institutional_market=taiwan_institutional_market,
        taiwan_futures_positions=taiwan_futures_positions,
        taiwan_market_pulse=taiwan_market_pulse,
        taiwan_market_stocks=taiwan_market_stocks,
        research_states=research_states,
        post_earnings_reviews=post_earnings_reviews,
        trade_journal=trade_journal,
        ticker_history=ticker_history,
        history_overview=history_overview,
        settings=config.settings,
    )
    report = derive_portfolio_weights(report)
    write_report(report, output_dir, local_api_token=get_or_create_local_api_token())
    return report


def _apply_plan_defaults(
    research_states: dict[str, TickerResearchState],
    tickers: list[TickerConfig],
) -> dict[str, TickerResearchState]:
    """Fill research fields from YAML defaults; a non-empty DB value always wins.

    YAML `research:` and `plan:` are the baseline review state/playbook; the DB
    row (edited in the UI and round-tripped via export/import) overrides it
    field-by-field. An empty DB field falls back to YAML so a freshly-seeded
    ticker shows its thesis and plan.
    """
    merged = dict(research_states)
    for ticker in tickers:
        plan = ticker.plan
        research = ticker.research
        if plan.is_empty and research.is_empty:
            continue
        symbol = ticker.symbol
        state = merged.get(symbol) or TickerResearchState(ticker=symbol)
        merged[symbol] = replace(
            state,
            tag=state.tag or research.tag,
            thesis_state=state.thesis_state or research.thesis_state,
            thesis_trigger=state.thesis_trigger or research.thesis_trigger,
            thesis_text=state.thesis_text or research.thesis_text,
            note=state.note or research.note,
            revisit_date=state.revisit_date or research.revisit_date,
            review_status=state.review_status if state.review_status != "not-reviewed" else (research.review_status or state.review_status),
            bull_case=state.bull_case or plan.bull_case,
            bear_case=state.bear_case or plan.bear_case,
            entry_plan=state.entry_plan or plan.entry_plan,
            add_zone=state.add_zone or plan.add_zone,
            reduce_zone=state.reduce_zone or plan.reduce_zone,
            stop_loss=state.stop_loss or plan.stop_loss,
        )
    return merged


def _apply_position_overrides(
    tickers: list[TickerConfig],
    research_states: dict[str, TickerResearchState],
) -> list[TickerConfig]:
    result: list[TickerConfig] = []
    for ticker in tickers:
        state = research_states.get(ticker.symbol)
        override = state.position if state else None
        if override is None:
            result.append(ticker)
            continue
        base = ticker.position
        result.append(
            replace(
                ticker,
                position=replace(
                    base,
                    status=override.status or base.status,
                    shares=override.shares if override.shares is not None else base.shares,
                    avg_cost=override.avg_cost if override.avg_cost is not None else base.avg_cost,
                    portfolio_weight=(
                        override.portfolio_weight
                        if override.portfolio_weight is not None
                        else base.portfolio_weight
                    ),
                    position_size=(
                        override.position_size
                        if override.position_size is not None
                        else base.position_size
                    ),
                    stop_loss=override.stop_loss if override.stop_loss is not None else base.stop_loss,
                    sector=override.sector or base.sector,
                ),
            )
        )
    return result


def _fetch_all_tickers(
    tickers: list[TickerConfig],
    *,
    news_provider: GoogleNewsRssProvider,
    signals_by_ticker: dict[str, list[XSignal]],
    fetch_news: bool,
    fetch_valuation: bool,
    fetch_nasdaq_price_fallback: bool = False,
    fetch_coinbase_crypto_price_fallback: bool = False,
    fetch_yahoo_chart_price_fallback: bool = False,
    fetch_nasdaq_fundamental_fallback: bool = False,
    fetch_earnings_calendar: bool = False,
    fetch_nasdaq_earnings_calendar: bool | None = None,
    price_fallback_as_of: date | None = None,
    news_as_of: datetime | None = None,
    lookback_days: int,
    max_articles: int,
    max_workers: int,
    progress: bool,
    prefetched_valuations: dict[str, object] | None = None,
) -> list[TickerReport]:
    total = len(tickers)
    if progress:
        print(f"Fetching {total} tickers with {max_workers} workers...", file=sys.stderr, flush=True)

    def worker(ticker: TickerConfig) -> TickerReport:
        return _fetch_one_ticker(
            ticker,
            news_provider=news_provider,
            signals=signals_by_ticker.get(ticker.symbol, []),
            fetch_news=fetch_news,
            fetch_valuation=fetch_valuation,
            fetch_nasdaq_price_fallback=fetch_nasdaq_price_fallback,
            fetch_coinbase_crypto_price_fallback=fetch_coinbase_crypto_price_fallback,
            fetch_yahoo_chart_price_fallback=fetch_yahoo_chart_price_fallback,
            fetch_nasdaq_fundamental_fallback=fetch_nasdaq_fundamental_fallback,
            fetch_earnings_calendar=fetch_earnings_calendar,
            fetch_nasdaq_earnings_calendar=fetch_nasdaq_earnings_calendar,
            price_fallback_as_of=price_fallback_as_of,
            news_as_of=news_as_of,
            lookback_days=lookback_days,
            max_articles=max_articles,
            cached_valuation=(prefetched_valuations or {}).get(ticker.symbol),
        )

    results: dict[str, TickerReport] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(worker, ticker): ticker for ticker in tickers}
        for future in as_completed(futures):
            ticker = futures[future]
            try:
                results[ticker.symbol] = future.result()
            except Exception as exc:
                logger.warning("Worker crashed for %s", ticker.symbol, exc_info=True)
                results[ticker.symbol] = TickerReport(
                    ticker=ticker,
                    articles=[],
                    x_signals=signals_by_ticker.get(ticker.symbol, []),
                    valuation=None,
                    earnings=None,
                    warnings=[f"Worker crashed: {exc}"],
                )
            if progress:
                done = len(results)
                print(f"  [{done}/{total}] {ticker.symbol}", file=sys.stderr, flush=True)

    return [results[ticker.symbol] for ticker in tickers]


def _retry_missing_us_fundamentals(
    ticker_reports: list[TickerReport],
    *,
    max_workers: int,
) -> list[TickerReport]:
    """Retry only incomplete US basics in a small public-endpoint batch.

    The first ticker pass prioritizes parallel price collection.  Nasdaq's
    quote-page endpoints can be slower under a large concurrent burst, so a
    second pass retries only the affected company rows with two workers. This
    makes a temporary partial response degrade to a dated cache only after a
    measured retry, without delaying ETFs, Taiwan, or crypto rows.
    """
    pending = [
        (index, item)
        for index, item in enumerate(ticker_reports)
        if (
            item.ticker.market == "us"
            and item.ticker.has_fundamentals
            and item.valuation is not None
            and _has_missing_core_fundamentals(item.valuation.metrics)
        )
    ]
    if not pending:
        return ticker_reports

    def refresh(index: int, item: TickerReport) -> tuple[int, TickerReport]:
        assert item.valuation is not None
        try:
            snapshot = fetch_nasdaq_us_fundamentals(item.ticker)
            values = {
                key: (value, snapshot.as_of_date, snapshot.source)
                for key, value in snapshot.metrics.items()
                if value is not None
            }
            merged, filled = _merge_dated_fundamental_values(item.valuation, values)
            if not filled:
                return index, item
            return index, replace(
                item,
                valuation=merged,
                warnings=[
                    *item.warnings,
                    "Nasdaq 公開摘要與 EPS 重試成功；已補足 "
                    f"{len(filled)} 項美股基本面欄位。",
                ],
            )
        except Exception:
            logger.warning(
                "Nasdaq fundamentals retry failed for %s",
                item.ticker.symbol,
                exc_info=True,
            )
            return index, item

    refreshed = list(ticker_reports)
    with ThreadPoolExecutor(max_workers=max(1, min(2, max_workers))) as pool:
        futures = [pool.submit(refresh, index, item) for index, item in pending]
        for future in as_completed(futures):
            index, item = future.result()
            refreshed[index] = item
    return refreshed


def _apply_valuation_fallbacks(
    conn: sqlite3.Connection,
    ticker_reports: list[TickerReport],
    report_date: date,
) -> list[TickerReport]:
    result: list[TickerReport] = []
    for item in ticker_reports:
        if item.valuation and _has_usable_valuation(item.valuation.metrics):
            result.append(item)
            continue

        fallback = load_latest_valuation_snapshot(
            conn,
            item.ticker.symbol,
            before_or_on=report_date,
        )
        if not fallback:
            result.append(item)
            continue

        fallback_price_date = _valuation_price_date(fallback)
        age_sessions = _completed_market_sessions_between(
            fallback_price_date,
            report_date,
            market=item.ticker.market,
        )
        if age_sessions > VALUATION_FALLBACK_MAX_AGE_SESSIONS:
            warnings = [
                *item.warnings,
                (
                    "估值備援資料已過期：最近價格日 "
                    f"{fallback_price_date.isoformat()}，已相隔 {age_sessions} 個預期交易日；"
                    "本次不顯示為最新價格。"
                ),
            ]
            result.append(replace(item, warnings=warnings))
            continue

        warnings = [
            *item.warnings,
            f"Valuation fallback used: latest available {fallback.as_of_date.isoformat()} from {fallback.source}.",
        ]
        result.append(replace(item, valuation=fallback, warnings=warnings))
    return result


def _apply_taiwan_official_price_fallbacks(
    ticker_reports: list[TickerReport],
    market_stocks: list[TaiwanMarketStockSnapshot],
    report_date: date,
) -> list[TickerReport]:
    """Use a recent TWSE/TPEx official close when the quote provider is down.

    The Taiwan market provider already retrieves and persists official daily
    stock rows for the dashboard. Reusing those exact session closes keeps the
    individual ticker card consistent with the Taiwan market section. When a
    sufficient official history is available, history-only indicators such as
    RSI are derived from the official closes; EPS, estimates, and targets stay
    empty because they are not present in the price feed. A stale official row
    is never relabelled as a current close.
    """
    latest_by_key: dict[tuple[str, str], TaiwanMarketStockSnapshot] = {}
    history_by_key: defaultdict[tuple[str, str], list[TaiwanMarketStockSnapshot]] = defaultdict(list)
    for stock in market_stocks:
        if stock.market not in {"twse", "tpex"} or stock.as_of_date > report_date:
            continue
        key = (stock.market, stock.symbol)
        history_by_key[key].append(stock)
        prior = latest_by_key.get(key)
        if prior is None or stock.as_of_date > prior.as_of_date:
            latest_by_key[key] = stock

    result: list[TickerReport] = []
    for item in ticker_reports:
        if (
            item.ticker.market not in {"twse", "tpex"}
            or (item.valuation is not None and _has_usable_valuation(item.valuation.metrics))
        ):
            result.append(item)
            continue
        stock = latest_by_key.get((item.ticker.market, item.ticker.symbol))
        if stock is None:
            result.append(item)
            continue
        age_sessions = _completed_market_sessions_between(
            stock.as_of_date,
            report_date,
            market=item.ticker.market,
        )
        if age_sessions > VALUATION_FALLBACK_MAX_AGE_SESSIONS:
            result.append(
                replace(
                    item,
                    warnings=[
                        *item.warnings,
                        (
                            "台股官方價格備援資料已過期：最近收盤日 "
                            f"{stock.as_of_date.isoformat()}，已相隔 {age_sessions} 個預期交易日；"
                            "本次不顯示為最新價格。"
                        ),
                    ],
                )
            )
            continue

        metrics = normalize_yfinance_metrics({})
        metrics.update(empty_analyst_target_metrics())
        metrics.update(empty_estimate_metrics())
        metrics.update(empty_technical_indicators())
        previous_close: float | None = None
        denominator = 1.0 + stock.change_pct / 100.0
        if denominator > 0:
            previous_close = round(stock.close / denominator, 6)
        metrics.update({
            "last_close": stock.close,
            "previous_close": previous_close,
            "price_history_as_of_date": stock.as_of_date.isoformat(),
        })
        history = sorted(
            {
                snapshot.as_of_date: snapshot
                for snapshot in history_by_key[(item.ticker.market, item.ticker.symbol)]
            }.values(),
            key=lambda snapshot: snapshot.as_of_date,
        )
        if len(history) >= 2:
            # Official TWSE/TPEx rows are close/volume data rather than full
            # OHLC bars.  Keep the frame close/volume-only so RSI, moving
            # averages, returns, and the chart remain available without
            # fabricating intraday highs/lows, ATR, or gap data.
            frame = pd.DataFrame(
                [
                    {
                        "Close": snapshot.close,
                        "Volume": snapshot.trading_shares,
                    }
                    for snapshot in history
                ],
                index=pd.DatetimeIndex([snapshot.as_of_date for snapshot in history]),
            )
            metrics.update(
                technical_indicators_from_history(
                    frame,
                    include_chart=True,
                    chart_history_limit=60,
                )
            )
        valuation = ValuationSnapshot(
            ticker=item.ticker.symbol,
            as_of_date=stock.as_of_date,
            source=TAIWAN_OFFICIAL_PRICE_SOURCE,
            metrics=metrics,
            retrieved_at=stock.retrieved_at,
        )
        result.append(
            replace(
                item,
                valuation=valuation,
                warnings=[
                    *item.warnings,
                    "Yahoo Finance 不可用；已改用 TWSE/TPEx 官方收盤資料補足台股價格。",
                ],
            )
        )
    return result


def _apply_taiwan_official_valuations(
    ticker_reports: list[TickerReport],
    official: dict[str, ValuationSnapshot],
) -> list[TickerReport]:
    """Merge official Taiwan trailing valuation without inventing FY1 data."""
    result: list[TickerReport] = []
    for item in ticker_reports:
        snapshot = official.get(item.ticker.symbol)
        valuation = item.valuation
        if snapshot is None or valuation is None or not item.ticker.has_fundamentals:
            result.append(item)
            continue

        metrics = dict(valuation.metrics)
        field_dates = dict(metrics.get("fundamentals_as_of_dates") or {})
        field_sources = dict(metrics.get("fundamentals_sources") or {})
        filled: list[str] = []
        for key in ("trailing_pe", "price_to_book", "dividend_yield", "reported_issued_shares"):
            value = snapshot.metrics.get(key)
            if value is None:
                continue
            metrics[key] = value
            field_dates[key] = snapshot.as_of_date.isoformat()
            field_sources[key] = snapshot.source
            filled.append(key)

        close = _metric_number(metrics.get("last_close"))
        issued_shares = _metric_number(metrics.get("reported_issued_shares"))
        trailing_pe = _metric_number(metrics.get("trailing_pe"))
        if close is not None and issued_shares is not None and issued_shares > 0:
            metrics["market_cap"] = close * issued_shares
            field_dates["market_cap"] = snapshot.as_of_date.isoformat()
            field_sources["market_cap"] = snapshot.source
            filled.append("market_cap")
        if close is not None and trailing_pe is not None and trailing_pe > 0:
            metrics["ttm_eps"] = round(close / trailing_pe, 4)
            field_dates["ttm_eps"] = snapshot.as_of_date.isoformat()
            field_sources["ttm_eps"] = snapshot.source
            filled.append("ttm_eps")

        if not filled:
            result.append(item)
            continue
        metrics["fundamentals_as_of_dates"] = field_dates
        metrics["fundamentals_sources"] = field_sources
        dates = [str(value) for value in field_dates.values() if value]
        if dates:
            metrics["fundamentals_as_of_date"] = min(dates)
            metrics["fundamentals_latest_as_of_date"] = max(dates)
        result.append(
            replace(
                item,
                valuation=replace(valuation, metrics=metrics),
                warnings=[
                    *item.warnings,
                    "已用 TWSE／TPEx 官方資料補足台股 TTM P/E、P/B 與市值；"
                    "FY1 預估與共識目標仍只在可靠來源可用時顯示。",
                ],
            )
        )
    return result


def _apply_fundamental_fallbacks(
    conn: sqlite3.Connection,
    ticker_reports: list[TickerReport],
    report_date: date,
) -> list[TickerReport]:
    """Restore dated missing fundamentals beside a usable current price.

    A price-only fallback or a partial response from a full provider can both
    have an accurate close with empty valuation and analyst columns. Recover
    only *missing* fundamental fields from the recent last-known-good cache;
    never copy a historic close, technical indicator, or chart. Each copied
    field retains source/date metadata for the report and quality checks.
    """
    result: list[TickerReport] = []
    min_fundamental_date = report_date - timedelta(days=FUNDAMENTAL_FALLBACK_MAX_AGE_DAYS)
    min_forecast_date = report_date - timedelta(days=FORECAST_FALLBACK_MAX_AGE_DAYS)
    for item in ticker_reports:
        valuation = item.valuation
        if (
            valuation is None
            or not item.ticker.has_fundamentals
        ):
            result.append(item)
            continue

        metrics = dict(valuation.metrics)
        missing = [key for key in _FUNDAMENTAL_METRIC_KEYS if metrics.get(key) is None]
        if not missing:
            result.append(item)
            continue
        # Keep reported fundamentals (such as market cap and TTM EPS) for a
        # bounded 28 days, but give forward estimates a tighter 21-day window.
        # Otherwise an interrupted provider can leave a visibly old forward
        # P/E in every subsequent daily report.
        regular_missing = [
            key for key in missing if key not in _FORECAST_FALLBACK_METRIC_KEYS
        ]
        forecast_missing = [
            key for key in missing if key in _FORECAST_FALLBACK_METRIC_KEYS
        ]
        cached: dict[str, tuple[object, date, str]] = {}
        fallback_options = {
            "before_or_on": report_date,
            # Direct values from price-only snapshots are never trusted as
            # fresh fundamentals. Provenanced merged values are loaded below
            # using each field's original source and date.
            "excluded_sources": tuple(_PRICE_ONLY_FALLBACK_SOURCES),
        }
        age_groups = (
            (regular_missing, min_fundamental_date),
            (forecast_missing, min_forecast_date),
        )
        for names, minimum_date in age_groups:
            if not names:
                continue
            direct = load_latest_valuation_metrics(
                conn,
                item.ticker.symbol,
                metric_names=names,
                after_or_on=minimum_date,
                **fallback_options,
            )
            provenanced = load_latest_provenanced_valuation_metrics(
                conn,
                item.ticker.symbol,
                metric_names=names,
                before_or_on=report_date,
                after_or_on=minimum_date,
                included_sources=tuple(_PRICE_ONLY_FALLBACK_SOURCES),
            )
            for key in names:
                candidates = [
                    candidate
                    for candidate in (direct.get(key), provenanced.get(key))
                    if candidate is not None
                ]
                if candidates:
                    cached[key] = max(candidates, key=lambda candidate: candidate[1])
        if not cached:
            result.append(item)
            continue

        merged, filled = _merge_dated_fundamental_values(valuation, cached)
        if not filled:
            result.append(item)
            continue
        oldest_date = merged.metrics.get("fundamentals_as_of_date")
        newest_date = merged.metrics.get("fundamentals_latest_as_of_date")
        warnings = [
            *item.warnings,
            (
                "Fundamental fallback used: restored "
                f"{len(filled)} dated fields from {oldest_date or 'cached'} to "
                f"{newest_date or 'cached'}; price and technicals remain on the current source."
            ),
        ]
        result.append(
            replace(
                item,
                valuation=merged,
                warnings=warnings,
            )
        )
    return result


def _merge_dated_fundamental_values(
    valuation: ValuationSnapshot,
    values: dict[str, tuple[object, date, str]],
) -> tuple[ValuationSnapshot, list[str]]:
    """Fill missing fundamentals while preserving price/technical provenance."""
    metrics = dict(valuation.metrics)
    prior_dates = metrics.get("fundamentals_as_of_dates")
    prior_sources = metrics.get("fundamentals_sources")
    field_dates = dict(prior_dates) if isinstance(prior_dates, dict) else {}
    field_sources = dict(prior_sources) if isinstance(prior_sources, dict) else {}
    prior_fields = metrics.get("fundamentals_fallback_fields")
    fields = set(prior_fields) if isinstance(prior_fields, list) else set()
    filled: list[str] = []
    for key, (value, as_of_date, source) in values.items():
        if value is None or metrics.get(key) is not None:
            continue
        metrics[key] = value
        field_dates[key] = as_of_date.isoformat()
        field_sources[key] = source
        fields.add(key)
        filled.append(key)

    # Any P/E supplied by a fallback carries its old close.  Recalculate from
    # the current close when the associated dated EPS is available.
    last_close = _metric_number(metrics.get("last_close"))
    for pe_key, eps_key in (("trailing_pe", "ttm_eps"), ("forward_pe", "forward_eps")):
        eps = _metric_number(metrics.get(eps_key))
        if last_close is not None and eps is not None and eps > 0:
            metrics[pe_key] = round(last_close / eps, 4)
            if eps_key in field_dates:
                field_dates[pe_key] = str(field_dates[eps_key])
                field_sources[pe_key] = str(field_sources.get(eps_key, ""))
                fields.add(pe_key)
                if pe_key not in filled:
                    filled.append(pe_key)

    if not filled:
        return valuation, []
    metrics["fundamentals_fallback_fields"] = sorted(fields)
    metrics["fundamentals_as_of_dates"] = field_dates
    metrics["fundamentals_sources"] = field_sources
    dated = [str(value) for value in field_dates.values() if value]
    if dated:
        metrics["fundamentals_as_of_date"] = min(dated)
        metrics["fundamentals_latest_as_of_date"] = max(dated)
    return replace(valuation, metrics=metrics), sorted(filled)


def _has_missing_core_fundamentals(metrics: dict[str, object]) -> bool:
    return (
        any(metrics.get(key) is None for key in ("market_cap", "ttm_eps", "forward_eps"))
    ) or (
        metrics.get("analyst_target_mean") is None
        and metrics.get("analyst_target_median") is None
    )


def _metric_number(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    number = float(value)
    return number if number == number else None


def _apply_earnings_fallbacks(
    conn: sqlite3.Connection,
    ticker_reports: list[TickerReport],
    report_date: date,
    *,
    known_at: datetime | None = None,
    timezone_name: str = "Asia/Taipei",
) -> list[TickerReport]:
    """Backfill a known earnings date from prior runs when the live fetch is empty."""
    result: list[TickerReport] = []
    for item in ticker_reports:
        if not item.ticker.has_earnings:
            result.append(replace(item, earnings=None))
            continue
        if item.earnings is not None and item.earnings.ticker != item.ticker.symbol:
            item = replace(item, earnings=None, warnings=[
                *item.warnings, "財報來源代碼不符；已拒絕套用至此標的。",
            ])
        if item.earnings is not None and item.earnings.earnings_date is not None:
            # Preserve revisions even after the event day, so a later outage
            # cannot revive a superseded future estimate from another source.
            save_earnings(conn, item.earnings)
        cached = load_latest_earnings_schedule(
            conn,
            item.ticker.symbol,
            known_on_or_before=report_date,
            known_at=known_at,
            timezone_name=timezone_name,
        )
        # Resolve only observations inside the same knowledge cutoff. The live
        # observation was persisted above and must pass that cutoff too.
        chosen = cached
        if chosen is None or chosen.earnings_date < report_date or not schedule_is_fresh(chosen, report_date):
            if chosen is not None:
                result.append(
                    replace(
                        item,
                        earnings=None,
                        last_earnings=chosen if chosen.earnings_date < report_date else None,
                        warnings=[
                            *item.warnings,
                            (
                                f"最新財報行程 {chosen.earnings_date.isoformat()}（{chosen.source}）"
                                "日期已過或來源逾期；下次日期未確認，不回用舊預估。"
                                "只有公司公布證據才能標示已公布，預估日不標示為已公布。"
                            ),
                        ],
                    )
                )
            else:
                result.append(replace(item, earnings=None))
            continue
        result.append(replace(item, earnings=chosen))
    return result


def _apply_estimate_revision_history(
    conn: sqlite3.Connection,
    ticker_reports: list[TickerReport],
    report_date: date,
) -> list[TickerReport]:
    result: list[TickerReport] = []
    anchor = report_date - timedelta(days=30)
    for item in ticker_reports:
        if not item.valuation:
            result.append(item)
            continue
        prior = load_latest_valuation_snapshot(conn, item.ticker.symbol, before_or_on=anchor)
        if not prior:
            result.append(item)
            continue
        metrics = dict(item.valuation.metrics)
        _fill_revision_metric(metrics, prior.metrics, "next_fy_revenue", "fy1_revenue_revision_30d")
        _fill_revision_metric(metrics, prior.metrics, "next_q_revenue", "next_q_revenue_revision_30d")
        result.append(replace(item, valuation=replace(item.valuation, metrics=metrics)))
    return result


def _fill_revision_metric(
    metrics: dict[str, object],
    prior_metrics: dict[str, object],
    source_key: str,
    revision_key: str,
) -> None:
    if metrics.get(revision_key) is not None:
        return
    current = metrics.get(source_key)
    prior = prior_metrics.get(source_key)
    if not isinstance(current, (int, float)) or not isinstance(prior, (int, float)):
        return
    if current != current or prior != prior or prior == 0:
        return
    metrics[revision_key] = round((float(current) - float(prior)) / abs(float(prior)) * 100.0, 2)


def _has_usable_valuation(metrics: dict[str, object]) -> bool:
    return metrics.get("last_close") is not None


def _valuation_price_date(valuation: object) -> date:
    """Return the most recent underlying market session for a cached snapshot."""
    metrics = getattr(valuation, "metrics", {})
    candidate = metrics.get("price_history_as_of_date") if isinstance(metrics, dict) else None
    if candidate:
        try:
            return date.fromisoformat(str(candidate)[:10])
        except ValueError:
            pass
    as_of_date = getattr(valuation, "as_of_date", None)
    if isinstance(as_of_date, date):
        return as_of_date
    raise ValueError("Valuation fallback is missing a usable price date")


def _fetch_one_ticker(
    ticker: TickerConfig,
    *,
    news_provider: GoogleNewsRssProvider,
    signals: list[XSignal],
    fetch_news: bool,
    fetch_valuation: bool,
    fetch_nasdaq_price_fallback: bool = False,
    fetch_coinbase_crypto_price_fallback: bool = False,
    fetch_yahoo_chart_price_fallback: bool = False,
    fetch_nasdaq_fundamental_fallback: bool = False,
    fetch_earnings_calendar: bool = False,
    fetch_nasdaq_earnings_calendar: bool | None = None,
    price_fallback_as_of: date | None = None,
    news_as_of: datetime | None = None,
    lookback_days: int,
    max_articles: int,
    cached_valuation: object = None,
) -> TickerReport:
    warnings: list[str] = []
    articles = []
    valuation = None
    earnings = None
    earnings_fetch_failed = False

    if fetch_news:
        articles, news_warnings = news_provider.fetch_for_ticker(
            ticker,
            lookback_days=lookback_days,
            max_articles=max_articles,
            as_of=news_as_of,
        )
        warnings.extend(news_warnings)

    if cached_valuation is not None:
        valuation = cached_valuation
    elif fetch_valuation:
        if cached_valuation is None:
            last_exc: Exception | None = None
            for attempt in range(_VALUATION_MAX_RETRIES + 1):
                try:
                    valuation = fetch_yfinance_valuation(ticker)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < _VALUATION_MAX_RETRIES:
                        time.sleep(2 ** attempt)
            if last_exc is not None:
                logger.warning(
                    "Valuation fetch failed for %s after %d attempts",
                    ticker.symbol,
                    _VALUATION_MAX_RETRIES + 1,
                    exc_info=True,
                )
                warnings.append(
                    f"估值資料取得失敗（已重試 {_VALUATION_MAX_RETRIES + 1} 次）；"
                    "詳細錯誤請見執行日誌。"
                )

    if fetch_earnings_calendar and fetch_valuation and ticker.has_earnings:
        try:
            earnings = fetch_yfinance_earnings_date(ticker)
        except Exception:
            logger.warning("Yahoo earnings date fetch failed for %s", ticker.symbol, exc_info=True)
            earnings_fetch_failed = True

    should_fetch_nasdaq_earnings = (
        fetch_earnings_calendar
        if fetch_nasdaq_earnings_calendar is None
        else fetch_nasdaq_earnings_calendar
    )
    if should_fetch_nasdaq_earnings and ticker.market == "us" and ticker.has_earnings:
        try:
            nasdaq_earnings = fetch_nasdaq_earnings_date(ticker)
            if (
                earnings is not None
                and earnings.earnings_date is not None
                and earnings.earnings_date != nasdaq_earnings.earnings_date
            ):
                warnings.append(
                    "財報日期來源不一致："
                    f"yfinance {earnings.earnings_date.isoformat()}、"
                    f"Nasdaq {nasdaq_earnings.earnings_date.isoformat()}；"
                    "本次採用 Nasdaq 公開財報日曆。"
                )
            earnings = nasdaq_earnings
        except EarningsCalendarUnavailable:
            logger.info("Nasdaq has no next earnings schedule for %s", ticker.symbol)
            earnings_fetch_failed = True
        except Exception:
            logger.warning("Nasdaq earnings date fetch failed for %s", ticker.symbol, exc_info=True)
            earnings_fetch_failed = True

    earnings_anchor = price_fallback_as_of or datetime.now().date()
    if (
        earnings is not None
        and earnings.earnings_date is not None
        and earnings.earnings_date < earnings_anchor
    ):
        warnings.append(
            f"財報預估日 {earnings.earnings_date.isoformat()} 已過期且未取得公布證據；"
            "本次不標示為已公布。"
        )
        # Keep the observed schedule until the cache resolver sees it.  The
        # resolver persists this revision and removes it from upcoming events.
    elif (
        (fetch_earnings_calendar or should_fetch_nasdaq_earnings)
        and ticker.has_earnings
        and earnings is None
        and earnings_fetch_failed
    ):
        warnings.append("財報日期暫時無法取得；不使用過期日期推定已公布。")

    if (
        fetch_yahoo_chart_price_fallback
        and ticker.market in {"twse", "tpex"}
        and (valuation is None or not _has_usable_valuation(valuation.metrics))
    ):
        try:
            valuation = fetch_yahoo_chart_price_valuation(
                ticker,
                as_of=price_fallback_as_of,
            )
            warnings.append(
                "Yahoo quoteSummary 暫時不可用；已改用獨立 Chart 日線補足台股價格與技術指標。"
            )
        except Exception:
            logger.warning("Yahoo chart fallback failed for %s", ticker.symbol, exc_info=True)
            warnings.append("Yahoo Chart 台股日線備援暫時無法取得；將嘗試交易所收盤價。")

    if (
        fetch_nasdaq_price_fallback
        and ticker.market == "us"
        and (valuation is None or not _has_usable_valuation(valuation.metrics))
    ):
        try:
            valuation = fetch_nasdaq_us_price_valuation(ticker, as_of=price_fallback_as_of)
            warnings.append("Yahoo Finance 不可用；已改用 Nasdaq 公開歷史日線補足美股價格。")
        except Exception as exc:
            logger.warning("Nasdaq price fallback failed for %s", ticker.symbol, exc_info=True)
            warnings.append("Nasdaq 美股價格備援暫時無法取得；本次不顯示最新價格。")

    if (
        fetch_coinbase_crypto_price_fallback
        and ticker.market == "crypto"
        and (valuation is None or not _has_usable_valuation(valuation.metrics))
    ):
        try:
            valuation = fetch_coinbase_crypto_price_valuation(
                ticker,
                as_of=price_fallback_as_of,
            )
            warnings.append("Yahoo Finance 不可用；已改用 Coinbase Exchange 公開日 K 線補足加密資產價格。")
        except Exception:
            logger.warning("Coinbase crypto price fallback failed for %s", ticker.symbol, exc_info=True)
            warnings.append("Coinbase 加密資產價格備援暫時無法取得；本次不顯示最新價格。")

    if (
        fetch_nasdaq_fundamental_fallback
        and ticker.market == "us"
        and ticker.has_fundamentals
        and valuation is not None
        and _has_missing_core_fundamentals(valuation.metrics)
    ):
        try:
            nasdaq_fundamentals = fetch_nasdaq_us_fundamentals(ticker)
            values = {
                key: (value, nasdaq_fundamentals.as_of_date, nasdaq_fundamentals.source)
                for key, value in nasdaq_fundamentals.metrics.items()
                if value is not None
            }
            valuation, filled = _merge_dated_fundamental_values(valuation, values)
            if filled:
                warnings.append(
                    "Yahoo Finance 基本面暫時不可用；已改用 Nasdaq 公開摘要與 EPS 補足 "
                    f"{len(filled)} 項欄位。"
                )
        except Exception:
            logger.warning("Nasdaq fundamentals fallback failed for %s", ticker.symbol, exc_info=True)
            warnings.append("Nasdaq 美股基本面備援暫時無法取得；會改用有日期的最近有效快取。")

    return TickerReport(
        ticker=ticker,
        articles=articles,
        x_signals=signals,
        valuation=valuation,
        earnings=earnings,
        warnings=warnings,
    )
