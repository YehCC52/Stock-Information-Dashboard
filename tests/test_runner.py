from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from unittest.mock import patch

import stock_daily_research.runner as runner
from stock_daily_research.models import DailyReport, InvestmentPlan, MarketContext, MarketSentiment, PositionConfig, PremarketSnapshot, ResearchDefaults, TaiwanMarketStockSnapshot, TickerConfig, TickerReport, TickerResearchState, ValuationSnapshot
from stock_daily_research.runner import _apply_earnings_fallbacks, _apply_fundamental_fallbacks, _apply_plan_defaults, _apply_position_overrides, _apply_taiwan_official_price_fallbacks, _apply_taiwan_official_valuations, _compact_global_warnings, _completed_market_sessions_between, _fetch_one_ticker, _has_usable_valuation, _report_integrity_findings, _retry_missing_us_fundamentals, _right_side_history_status, run_daily
from stock_daily_research.storage import init_db, save_report, save_valuation


_ORIGINAL_YAHOO_HEALTH_CHECK = runner._yahoo_finance_available
_ORIGINAL_NASDAQ_HEALTH_CHECK = runner._nasdaq_finance_available


CONFIG_BODY = """
settings:
  report_timezone: UTC
  news:
    lookback_days: 3
    max_articles_per_ticker: 5
tickers:
  - symbol: NVDA
    company_name: NVIDIA Corporation
    trusted_news_domains:
      - reuters.com
"""


@pytest.fixture(autouse=True)
def _assume_yahoo_dns_is_available(monkeypatch):
    """Keep runner tests deterministic; health-check behavior has its own tests."""
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: True)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: True)
    monkeypatch.setattr(runner, "_nasdaq_history_available", lambda: False)
    # Availability is not a mock response. Unspecified fallbacks must never
    # silently reach real exchanges and make the outcome depend on DNS.
    def unavailable(*args, **kwargs):
        raise RuntimeError("No controlled provider response configured for this test")
    for name in ("fetch_nasdaq_us_price_valuation", "fetch_nasdaq_us_fundamentals",
                 "fetch_nasdaq_earnings_date", "fetch_coinbase_crypto_price_valuation",
                 "fetch_kraken_crypto_price_valuation",
                 "fetch_yahoo_chart_price_valuation"):
        monkeypatch.setattr(runner, name, unavailable)
    monkeypatch.setattr(runner.FinraMarginProvider, "fetch", unavailable)


@pytest.fixture(autouse=True)
def _reject_uncontrolled_http_requests(monkeypatch):
    import requests
    attempted = []
    def blocked(_session, method, url, *args, **kwargs):
        attempted.append((method, url))
        raise AssertionError(f"Uncontrolled network in runner test: {method} {url}")
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)
    yield
    assert not attempted, f"Provider exceptions must not hide unintended HTTP calls: {attempted}"


@pytest.fixture
def friday_after_us_close(monkeypatch):
    observed = datetime(2026, 12, 11, 22, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    monkeypatch.setattr(runner, "datetime", Clock)
    return observed


def test_right_side_history_status_requires_execution_ready() -> None:
    ready_check = {"status": "Right-side ready"}

    assert _right_side_history_status(ready_check, {"status": "ready"}) == "Right-side ready"
    assert _right_side_history_status(ready_check, {"status": "blocked"}) == "Execution blocked"
    assert _right_side_history_status(ready_check, {"status": "watch"}) == "Execution watch"
    assert _right_side_history_status(
        {"status": "Base building"},
        {"status": "watch"},
    ) == "Base building"


def test_price_freshness_counts_completed_sessions_not_calendar_days() -> None:
    assert _completed_market_sessions_between(
        date(2026, 9, 24),
        date(2026, 9, 29),
        market="twse",
    ) == 0
    assert _completed_market_sessions_between(
        date(2026, 9, 24),
        date(2026, 10, 2),
        market="twse",
    ) == 3
    assert _completed_market_sessions_between(
        date(2026, 9, 24),
        date(2026, 9, 29),
        market="us",
    ) == 2
    assert _completed_market_sessions_between(
        date(2026, 9, 24),
        date(2026, 9, 29),
        market="crypto",
    ) == 4
    assert _completed_market_sessions_between(
        date(2026, 4, 20),
        date(2026, 4, 28),
        market="us",
    ) == 5
def test_compact_global_warnings_groups_one_upstream_outage() -> None:
    warnings = [
        "SPY momentum unavailable.",
        "BTC-USD benchmark history unavailable.",
        "ES=F premarket snapshot unavailable.",
        "TWSE monthly revenue unavailable: NameResolutionError(...)",
        "TPEx dividend data unavailable: NameResolutionError(...)",
        "Taiwan margin maintenance fallback used from 2026-08-19.",
    ]

    compacted = _compact_global_warnings(warnings)

    assert compacted[0].startswith("Yahoo Finance 全域快照暫時無法取得（3 項）")
    assert compacted[1].startswith("台灣官方資料來源暫時無法取得（2 項）")
    assert compacted[2] == "Taiwan margin maintenance fallback used from 2026-08-19."


def test_yahoo_health_failure_skips_live_fetches_and_keeps_one_summary(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(
        "stock_daily_research.runner.fetch_market_sentiment",
        lambda: (_ for _ in ()).throw(AssertionError("Yahoo calls must be skipped")),
    )
    monkeypatch.setattr(
        "stock_daily_research.runner.fetch_yfinance_valuation",
        lambda _ticker: (_ for _ in ()).throw(AssertionError("Yahoo calls must be skipped")),
    )
    monkeypatch.setattr(
        "stock_daily_research.runner.fetch_nasdaq_us_price_valuation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("Nasdaq unavailable")),
    )

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "stock.sqlite3",
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
        fetch_taiwan_data=False,
    )

    assert any("Yahoo Finance 連線或暫時限流" in warning for warning in report.warnings)
    assert report.ticker_reports[0].valuation is None


def test_yahoo_health_failure_uses_nasdaq_price_fallback(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    fallback = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source="Nasdaq 公開歷史日線（美股價格備援）",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {},
            "unverified_period_fields": [],
            "last_close": 101.0,
            "previous_close": 100.0,
            "price_history_as_of_date": "2026-04-27",
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    requested: dict[str, object] = {}

    def fake_fallback(ticker, *, as_of=None):
        requested["ticker"] = ticker.symbol
        requested["as_of"] = as_of
        return fallback

    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", fake_fallback)

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "stock.sqlite3",
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
        fetch_taiwan_data=False,
    )

    item = report.ticker_reports[0]
    assert requested == {"ticker": "NVDA", "as_of": date(2026, 4, 28)}
    assert item.valuation == fallback
    assert any("Nasdaq 公開歷史日線" in warning for warning in item.warnings)


def test_historical_report_uses_bounded_price_history_and_skips_current_only_sources(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = _write_config(tmp_path)
    historical_date = date(2026, 4, 28)
    calls: list[date | None] = []
    news_cutoffs: list[datetime | None] = []
    historical_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=historical_date,
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {},
            "unverified_period_fields": [],
            "last_close": 101.0,
            "previous_close": 100.0,
            "rsi_14": 55.0,
            "price_history_as_of_date": historical_date.isoformat(),
        },
        retrieved_at=datetime.now(timezone.utc),
    )

    monkeypatch.setattr(
        runner,
        "fetch_yfinance_valuation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("historical report must not fetch current yfinance valuation")
        ),
    )
    monkeypatch.setattr(
        runner,
        "fetch_yfinance_earnings_date",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("historical report must not fetch current earnings")
        ),
    )
    monkeypatch.setattr(
        runner,
        "fetch_market_sentiment",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("historical report must not fetch current market sentiment")
        ),
    )
    def fake_historical_news(self, ticker, lookback_days, max_articles, as_of=None):
        news_cutoffs.append(as_of)
        return [], []

    monkeypatch.setattr(
        runner.GoogleNewsRssProvider,
        "fetch_for_ticker",
        fake_historical_news,
    )

    def fake_history(_ticker, *, as_of=None):
        calls.append(as_of)
        return historical_price

    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", fake_history)

    report = run_daily(
        config_path=config_path,
        report_date=historical_date,
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "stock.sqlite3",
        fetch_news=True,
        fetch_valuation=True,
        fetch_macro=False,
        fetch_taiwan_data=False,
    )

    assert calls == [historical_date]
    assert report.ticker_reports[0].valuation == historical_price
    assert report.ticker_reports[0].articles == []
    assert news_cutoffs == [
        datetime(2026, 4, 28, 23, 59, 59, 999999, tzinfo=timezone.utc)
    ]


def test_yahoo_health_failure_does_not_disable_current_nasdaq_fundamentals(
    tmp_path: Path,
    monkeypatch,
    friday_after_us_close,
) -> None:
    config_path = _write_config(tmp_path)
    observed = friday_after_us_close
    today = observed.date()
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: True)
    price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=today,
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={
            "last_close": 101.0,
            "previous_close": 100.0,
            "rsi_14": 55.0,
            "price_history_as_of_date": today.isoformat(),
            "market_cap": None,
            "ttm_eps": None,
            "forward_eps": None,
            "analyst_target_mean": None,
        },
        retrieved_at=observed,
    )
    fundamentals = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=today,
        source=runner.NASDAQ_US_FUNDAMENTALS_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM"},
            "market_cap": 3_000_000_000_000,
            "ttm_eps": 4.0,
            "forward_eps": 5.0,
            "analyst_target_mean": 120.0,
        },
        retrieved_at=observed,
    )
    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", lambda *_args, **_kwargs: price)
    monkeypatch.setattr(runner, "fetch_nasdaq_us_fundamentals", lambda *_args, **_kwargs: fundamentals)
    monkeypatch.setattr(
        runner,
        "fetch_nasdaq_earnings_date",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("calendar unavailable")),
    )

    report = run_daily(
        config_path=config_path,
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "stock.sqlite3",
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
        fetch_taiwan_data=False,
    )

    metrics = report.ticker_reports[0].valuation.metrics
    assert metrics["last_close"] == 101.0
    assert metrics["market_cap"] == 3_000_000_000_000
    assert metrics["forward_eps"] == 5.0
    assert metrics["analyst_target_mean"] == 120.0
    assert metrics["fundamentals_sources"]["market_cap"] == runner.NASDAQ_US_FUNDAMENTALS_SOURCE


def test_offline_mode_uses_dated_cache_without_calling_live_providers(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    cached = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source="yfinance",
        metrics={
            "last_close": 101.0,
            "previous_close": 100.0,
            "rsi_14": 55.0,
            "market_cap": 3_000_000_000_000,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    with init_db(db_path) as conn:
        save_valuation(conn, cached)

    monkeypatch.setattr(
        runner,
        "_yahoo_finance_available",
        lambda: (_ for _ in ()).throw(AssertionError("offline mode must skip Yahoo health check")),
    )
    monkeypatch.setattr(
        runner,
        "fetch_nasdaq_us_price_valuation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("offline mode must skip Nasdaq")),
    )
    for name in (
        "fetch_market_sentiment",
        "fetch_market_context",
        "fetch_overnight_premarket",
    ):
        monkeypatch.setattr(
            runner,
            name,
            lambda *_args, _name=name, **_kwargs: (_ for _ in ()).throw(
                AssertionError(f"offline mode must skip {_name}")
            ),
        )
    monkeypatch.setattr(
        runner.OfficialMacroCalendarProvider,
        "fetch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("offline mode must skip macro fetch")
        ),
    )

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=True,
        fetch_valuation=True,
        fetch_macro=True,
        fetch_taiwan_data=False,
        offline=True,
    )

    assert report.ticker_reports[0].valuation is not None
    assert report.ticker_reports[0].valuation.metrics["last_close"] == 101.0
    assert any("離線備援模式" in warning for warning in report.warnings)


def test_price_only_cache_never_suppresses_a_retry_of_the_live_fallback(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    cached_price_only = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {},
            "unverified_period_fields": [],
            "last_close": 100.0,
            "technical_history_version": runner.TECHNICAL_HISTORY_VERSION,
            "analyst_target_median": None,
            "chart_close_60": [99.0, 100.0],
        },
        retrieved_at=datetime.now(timezone.utc),
    )
    fresh_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {},
            "unverified_period_fields": [],
            "last_close": 101.0,
            "price_history_as_of_date": "2026-04-28",
        },
        retrieved_at=datetime.now(timezone.utc),
    )
    calls: list[date | None] = []

    def fake_fallback(_ticker, *, as_of=None):
        calls.append(as_of)
        return fresh_price

    with init_db(db_path) as conn:
        save_valuation(conn, cached_price_only)
    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", fake_fallback)

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
        fetch_taiwan_data=False,
    )

    assert calls == [date(2026, 4, 28)]
    assert report.ticker_reports[0].valuation == fresh_price


def test_fetch_one_ticker_merges_live_nasdaq_fundamentals_with_price_fallback(monkeypatch) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={"last_close": 200.0, "market_cap": None, "ttm_eps": None, "forward_eps": None},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    fundamentals = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_FUNDAMENTALS_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM", "next_fy_eps": "NEXT_FY"},
            "market_cap": 3_000_000_000_000,
            "ttm_eps": 5.0,
            "forward_eps": 10.0,
            "next_fy_eps": 10.0,
            "analyst_target_mean": 240.0,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", lambda *_args, **_kwargs: price)
    monkeypatch.setattr(runner, "fetch_nasdaq_us_fundamentals", lambda *_args, **_kwargs: fundamentals)

    result = _fetch_one_ticker(
        ticker,
        news_provider=None,
        signals=[],
        fetch_news=False,
        fetch_valuation=False,
        fetch_nasdaq_price_fallback=True,
        fetch_nasdaq_fundamental_fallback=True,
        price_fallback_as_of=date(2026, 4, 28),
        lookback_days=3,
        max_articles=5,
    )

    assert result.valuation is not None
    assert result.valuation.metrics["last_close"] == 200.0
    assert result.valuation.metrics["market_cap"] == 3_000_000_000_000
    assert result.valuation.metrics["forward_pe"] == 20.0
    assert result.valuation.metrics["fundamentals_as_of_dates"]["forward_eps"] == "2026-04-28"
    assert result.valuation.metrics["fundamentals_sources"]["forward_eps"] == runner.NASDAQ_US_FUNDAMENTALS_SOURCE
    assert any("Nasdaq 公開摘要與 EPS" in warning for warning in result.warnings)


def test_fetch_one_ticker_replaces_expired_yahoo_earnings_with_nasdaq(monkeypatch) -> None:
    from stock_daily_research.models import EarningsDate

    ticker = TickerConfig(symbol="MU", company_name="Micron Technology, Inc.")
    yahoo_event = EarningsDate(
        ticker="MU",
        company_name=ticker.company_name,
        earnings_date=date(2026, 9, 24),
        time_of_day="unknown",
        fiscal_quarter=None,
        fiscal_year=None,
        eps_estimate=None,
        revenue_estimate=None,
        source="yfinance",
        source_retrieved_at=datetime(2026, 8, 24, tzinfo=timezone.utc),
    )
    nasdaq_event = EarningsDate(
        ticker="MU",
        company_name=ticker.company_name,
        earnings_date=date(2026, 9, 30),
        time_of_day="after_market",
        fiscal_quarter="Aug",
        fiscal_year=2026,
        eps_estimate=31.24,
        revenue_estimate=None,
        source="Nasdaq/Zacks 公開財報日曆（已排程）",
        source_retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(runner, "fetch_yfinance_earnings_date", lambda _ticker: yahoo_event)
    monkeypatch.setattr(runner, "fetch_nasdaq_earnings_date", lambda _ticker: nasdaq_event)

    result = _fetch_one_ticker(
        ticker,
        news_provider=None,
        signals=[],
        fetch_news=False,
        fetch_valuation=True,
        fetch_earnings_calendar=True,
        price_fallback_as_of=date(2026, 9, 26),
        cached_valuation=ValuationSnapshot(
            ticker=ticker.symbol, as_of_date=date(2026, 9, 25), source="yfinance",
            metrics={"last_close": 100.0},
            retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
        ),
        lookback_days=3,
        max_articles=5,
    )

    assert result.earnings == nasdaq_event
    assert any("來源不一致" in warning and "2026-09-30" in warning for warning in result.warnings)


def test_fetch_one_ticker_discards_unverified_past_earnings_estimate(monkeypatch) -> None:
    from stock_daily_research.models import EarningsDate

    ticker = TickerConfig(symbol="MU", company_name="Micron Technology, Inc.")
    stale_event = EarningsDate(
        ticker="MU",
        company_name=ticker.company_name,
        earnings_date=date(2026, 9, 24),
        time_of_day="unknown",
        fiscal_quarter=None,
        fiscal_year=None,
        eps_estimate=None,
        revenue_estimate=None,
        source="yfinance",
        source_retrieved_at=datetime(2026, 8, 24, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(runner, "fetch_yfinance_earnings_date", lambda _ticker: stale_event)
    monkeypatch.setattr(
        runner,
        "fetch_nasdaq_earnings_date",
        lambda _ticker: (_ for _ in ()).throw(RuntimeError("temporary failure")),
    )

    result = _fetch_one_ticker(
        ticker,
        news_provider=None,
        signals=[],
        fetch_news=False,
        fetch_valuation=True,
        fetch_earnings_calendar=True,
        price_fallback_as_of=date(2026, 9, 26),
        cached_valuation=ValuationSnapshot(
            ticker=ticker.symbol, as_of_date=date(2026, 9, 25), source="yfinance",
            metrics={"last_close": 100.0},
            retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
        ),
        lookback_days=3,
        max_articles=5,
    )

    # The observation reaches the cache resolver so it can supersede older
    # future estimates; it is not proof that earnings have been published.
    assert result.earnings == stale_event
    assert any("未取得公布證據" in warning for warning in result.warnings)


def test_earnings_fallback_never_turns_expired_schedule_into_reported_event(tmp_path: Path) -> None:
    from stock_daily_research.models import EarningsDate

    ticker = TickerConfig(symbol="MU", company_name="Micron Technology, Inc.")
    stale_event = EarningsDate(
        ticker="MU",
        company_name=ticker.company_name,
        earnings_date=date(2026, 9, 24),
        time_of_day="unknown",
        fiscal_quarter=None,
        fiscal_year=None,
        eps_estimate=None,
        revenue_estimate=None,
        source="yfinance",
        source_retrieved_at=datetime(2026, 8, 24, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=None, earnings=stale_event)

    with init_db(tmp_path / "stock.sqlite3") as conn:
        result = _apply_earnings_fallbacks(conn, [item], date(2026, 9, 26))[0]

    assert result.earnings is None
    assert any("不標示為已公布" in warning for warning in result.warnings)


def test_retry_missing_us_fundamentals_retries_only_incomplete_company_rows(monkeypatch) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={"last_close": 200.0, "market_cap": None, "ttm_eps": None, "forward_eps": None},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    fundamentals = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_FUNDAMENTALS_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM"},
            "market_cap": 3_000_000_000_000,
            "ttm_eps": 5.0,
            "forward_eps": 10.0,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    calls: list[str] = []

    def fake_fundamentals(ticker):
        calls.append(ticker.symbol)
        return fundamentals

    monkeypatch.setattr(runner, "fetch_nasdaq_us_fundamentals", fake_fundamentals)
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=price, earnings=None)
    result = _retry_missing_us_fundamentals([item], max_workers=6)[0]

    assert calls == ["NVDA"]
    assert result.valuation is not None
    assert result.valuation.metrics["forward_pe"] == 20.0
    assert any("重試成功" in warning for warning in result.warnings)


def test_fetch_one_ticker_uses_coinbase_for_crypto_when_yahoo_is_unavailable(monkeypatch) -> None:
    ticker = TickerConfig(
        symbol="BTC-USD",
        company_name="Bitcoin",
        market="crypto",
        has_fundamentals=False,
    )
    fallback = ValuationSnapshot(
        ticker="BTC-USD",
        as_of_date=date(2026, 4, 28),
        source="Coinbase Exchange 公開日 K 線（加密資產價格備援）",
        metrics={"last_close": 100_000.0, "previous_close": 99_000.0},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    requested: dict[str, object] = {}

    def fake_fallback(ticker, *, as_of=None):
        requested["ticker"] = ticker.symbol
        requested["as_of"] = as_of
        return fallback

    monkeypatch.setattr(runner, "fetch_coinbase_crypto_price_valuation", fake_fallback)
    result = _fetch_one_ticker(
        ticker,
        news_provider=None,
        signals=[],
        fetch_news=False,
        fetch_valuation=False,
        fetch_coinbase_crypto_price_fallback=True,
        price_fallback_as_of=date(2026, 4, 28),
        lookback_days=3,
        max_articles=5,
    )

    assert requested == {"ticker": "BTC-USD", "as_of": date(2026, 4, 28)}
    assert result.valuation is fallback
    assert any("Coinbase Exchange 公開日 K 線" in warning for warning in result.warnings)


def test_taiwan_official_close_fallback_does_not_invent_technical_or_eps_data() -> None:
    ticker = TickerConfig(
        symbol="2330.TW",
        company_name="台積電",
        market="twse",
        currency="TWD",
    )
    retrieved_at = datetime(2026, 4, 28, tzinfo=timezone.utc)
    official_row = TaiwanMarketStockSnapshot(
        as_of_date=date(2026, 4, 28),
        market="twse",
        symbol="2330.TW",
        company_name="台積電",
        industry_code="24",
        industry_name="半導體業",
        close=1000.0,
        change_pct=1.0,
        trading_shares=10_000_000.0,
        turnover_twd=10_000_000_000.0,
        foreign_net_shares=None,
        investment_trust_net_shares=None,
        dealer_net_shares=None,
        institutional_net_shares=None,
        source="TWSE MI_INDEX",
        retrieved_at=retrieved_at,
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=None, earnings=None)

    result = _apply_taiwan_official_price_fallbacks(
        [item], [official_row], date(2026, 4, 28)
    )[0]

    assert result.valuation is not None
    assert result.valuation.metrics["last_close"] == 1000.0
    assert result.valuation.metrics["previous_close"] == pytest.approx(990.09901)
    assert result.valuation.metrics["rsi_14"] is None
    assert result.valuation.metrics["ttm_eps"] is None
    assert result.valuation.metrics["price_history_as_of_date"] == "2026-04-28"
    assert result.valuation.source == runner.TAIWAN_OFFICIAL_PRICE_SOURCE
    assert any("TWSE/TPEx 官方收盤資料" in warning for warning in result.warnings)


@pytest.mark.parametrize(("prior_session", "reported_change", "expected_previous"), [
    (date(2026, 4, 24), None, 100.0),
    (date(2026, 4, 23), None, None),
    (date(2026, 4, 24), -5.0, 94.736842),
    (date(2026, 4, 24), 0.0, 90.0),
])
def test_taiwan_price_fallback_preserves_verified_previous_close(
    prior_session, reported_change, expected_previous,
) -> None:
    ticker = TickerConfig(symbol="0050.TW", company_name="元大台灣50", market="twse", currency="TWD")
    session = date(2026, 4, 27)
    current = TaiwanMarketStockSnapshot(
        as_of_date=session,
        market=ticker.market,
        symbol=ticker.symbol,
        company_name=ticker.company_name,
        industry_code="",
        industry_name="未分類",
        close=90.0,
        change_pct=0.0,
        trading_shares=1000.0,
        turnover_twd=90_000.0,
        foreign_net_shares=None,
        investment_trust_net_shares=None,
        dealer_net_shares=None,
        institutional_net_shares=None,
        source=runner.TAIWAN_OFFICIAL_PRICE_SOURCE,
        retrieved_at=datetime(2026, 4, 27, 8, tzinfo=timezone.utc),
    )
    prior = replace(current, as_of_date=prior_session, close=100.0)
    exchange_rows = []
    if reported_change is not None:
        exchange_rows = [replace(current, change_pct=reported_change, source="TWSE MI_INDEX")]
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=None, earnings=None)

    result = _apply_taiwan_official_price_fallbacks(
        [item], exchange_rows, session, cached_quotes=[prior, current],
    )[0]

    assert result.valuation is not None
    assert result.valuation.metrics["last_close"] == 90.0
    assert result.valuation.metrics["price_history_as_of_date"] == session.isoformat()
    assert result.valuation.metrics["previous_close"] == expected_previous


def test_taiwan_official_close_fallback_derives_rsi_from_history() -> None:
    ticker = TickerConfig(
        symbol="2330.TW",
        company_name="台積電",
        market="twse",
        currency="TWD",
    )
    retrieved_at = datetime(2026, 4, 28, tzinfo=timezone.utc)
    sessions = [date(2026, 4, day) for day in (28, 27, 24, 23, 22, 21, 20, 17, 16, 15, 14, 13, 10, 9, 8, 7)]
    official_rows = [
        TaiwanMarketStockSnapshot(
            as_of_date=session,
            market="twse",
            symbol="2330.TW",
            company_name="台積電",
            industry_code="24",
            industry_name="半導體業",
            close=900.0 + offset * 2.0,
            change_pct=0.5,
            trading_shares=10_000_000.0,
            turnover_twd=10_000_000_000.0,
            foreign_net_shares=None,
            investment_trust_net_shares=None,
            dealer_net_shares=None,
            institutional_net_shares=None,
            source="TWSE MI_INDEX",
            retrieved_at=retrieved_at,
        )
        for offset, session in enumerate(sessions)
    ]
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=None, earnings=None)

    result = _apply_taiwan_official_price_fallbacks(
        [item], official_rows, date(2026, 4, 28)
    )[0]

    assert result.valuation is not None
    assert result.valuation.metrics["rsi_14"] is not None
    assert result.valuation.metrics["price_history_sessions"] == 16
    assert result.valuation.metrics["chart_close_60"]
    assert result.valuation.metrics["ttm_eps"] is None


def test_taiwan_official_valuation_derives_market_cap_and_ttm_eps_only() -> None:
    ticker = TickerConfig(symbol="2330.TW", company_name="台積電", market="twse")
    price = ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=date(2026, 9, 24),
        source=runner.YAHOO_CHART_PRICE_SOURCE,
        metrics={"last_close": 1000.0, "rsi_14": 55.0},
        retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
    )
    official = ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=date(2026, 9, 24),
        source="TWSE 官方本益比／公司資料",
        metrics={
            "trailing_pe": 20.0,
            "price_to_book": 6.0,
            "reported_issued_shares": 25_000_000_000,
        },
        retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=price, earnings=None)

    result = _apply_taiwan_official_valuations([item], {ticker.symbol: official})[0]

    assert result.valuation.metrics["market_cap"] == 25_000_000_000_000
    assert result.valuation.metrics["ttm_eps"] == 50.0
    assert result.valuation.metrics["trailing_pe"] == 20.0
    assert result.valuation.metrics.get("forward_pe") is None
    assert result.valuation.metrics["fundamentals_sources"]["market_cap"] == official.source


def test_report_integrity_warns_but_publishes_when_technicals_are_missing() -> None:
    items = []
    for index in range(10):
        ticker = TickerConfig(
            symbol=f"23{index:02d}.TW",
            company_name=f"台股 {index}",
            market="twse",
        )
        valuation = ValuationSnapshot(
            ticker=ticker.symbol,
            as_of_date=date(2026, 9, 24),
            source=runner.TAIWAN_OFFICIAL_PRICE_SOURCE,
            metrics={
                "last_close": 100.0,
                "price_history_as_of_date": "2026-09-24",
                "rsi_14": None,
                "market_cap": 1_000_000_000.0,
            },
            retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
        )
        items.append(TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=valuation, earnings=None))

    warnings, blockers = _report_integrity_findings(items, date(2026, 9, 26))

    assert any("價格 10/10" in warning and "RSI 0/10" in warning for warning in warnings)
    assert blockers == []
    assert any("RSI 覆蓋率僅 0%" in warning and "報表照常發布" in warning for warning in warnings)


def test_report_integrity_blocks_market_wide_missing_prices() -> None:
    items = []
    for index in range(10):
        ticker = TickerConfig(
            symbol=f"25{index:02d}.TW",
            company_name=f"台股 {index}",
            market="twse",
        )
        valuation = ValuationSnapshot(
            ticker=ticker.symbol,
            as_of_date=date(2026, 9, 24),
            source=runner.TAIWAN_OFFICIAL_PRICE_SOURCE,
            metrics={"last_close": None, "rsi_14": None},
            retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
        )
        items.append(TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=valuation, earnings=None))

    _warnings, blockers = _report_integrity_findings(items, date(2026, 9, 26))

    assert blockers == ["台股價格覆蓋率僅 0%"]


def test_report_integrity_keeps_price_report_when_fundamentals_are_unavailable() -> None:
    items = []
    for index in range(10):
        ticker = TickerConfig(
            symbol=f"24{index:02d}.TW",
            company_name=f"台股 {index}",
            market="twse",
        )
        valuation = ValuationSnapshot(
            ticker=ticker.symbol,
            as_of_date=date(2026, 9, 24),
            source=runner.TAIWAN_OFFICIAL_PRICE_SOURCE,
            metrics={
                "last_close": 100.0,
                "price_history_as_of_date": "2026-09-24",
                "rsi_14": 55.0,
                "market_cap": None,
            },
            retrieved_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
        )
        items.append(TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=valuation, earnings=None))

    warnings, blockers = _report_integrity_findings(items, date(2026, 9, 26))

    assert blockers == []
    assert any("公司市值覆蓋率僅 0%" in warning and "保留 N/A" in warning for warning in warnings)


def test_fundamental_fallback_keeps_fresh_nasdaq_price_and_dates_cached_fields(tmp_path: Path) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    fresh_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={
            "last_close": 202.0,
            "previous_close": 200.0,
            "rsi_14": 62.0,
            "market_cap": None,
            "ttm_eps": None,
            "forward_eps": None,
            "forward_pe": None,
            "analyst_target_median": None,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    cached_fundamentals = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 20),
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM", "forward_pe": "NTM"},
            "last_close": 190.0,
            "market_cap": 2_900_000_000_000,
            "ttm_eps": 5.0,
            "forward_eps": 10.0,
            "forward_pe": 19.0,
            "analyst_target_median": 240.0,
        },
        retrieved_at=datetime(2026, 4, 20, tzinfo=timezone.utc),
    )
    item = TickerReport(
        ticker=ticker,
        articles=[],
        x_signals=[],
        valuation=fresh_price,
        earnings=None,
        warnings=["Yahoo Finance 不可用；已改用 Nasdaq 公開歷史日線補足美股價格。"],
    )

    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_valuation(conn, cached_fundamentals)
        result = _apply_fundamental_fallbacks(conn, [item], date(2026, 4, 28))[0]

    assert result.valuation is not None
    metrics = result.valuation.metrics
    assert metrics["last_close"] == 202.0
    assert metrics["previous_close"] == 200.0
    assert metrics["rsi_14"] == 62.0
    assert metrics["market_cap"] == 2_900_000_000_000
    assert metrics["forward_eps"] == 10.0
    assert metrics["forward_pe"] == 20.2
    assert metrics["analyst_target_median"] == 240.0
    assert metrics["fundamentals_as_of_dates"]["market_cap"] == "2026-04-20"
    assert metrics["fundamentals_sources"]["market_cap"] == "yfinance"
    assert any("Fundamental fallback used" in warning for warning in result.warnings)


def test_fundamental_fallback_reuses_provenanced_fields_from_prior_price_snapshot(
    tmp_path: Path,
) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    prior_merged = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"forward_eps": "NTM"},
            "last_close": 200.0,
            "market_cap": 2_900_000_000_000,
            "forward_eps": 10.0,
            "fundamentals_as_of_dates": {
                "market_cap": "2026-04-20",
                "forward_eps": "2026-04-20",
            },
            "fundamentals_sources": {
                "market_cap": runner.NASDAQ_US_FUNDAMENTALS_SOURCE,
                "forward_eps": runner.NASDAQ_US_FUNDAMENTALS_SOURCE,
            },
        },
        retrieved_at=datetime(2026, 4, 27, tzinfo=timezone.utc),
    )
    fresh_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={"last_close": 202.0, "market_cap": None, "forward_eps": None},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=fresh_price, earnings=None)

    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_valuation(conn, prior_merged)
        result = _apply_fundamental_fallbacks(conn, [item], date(2026, 4, 28))[0]

    metrics = result.valuation.metrics
    assert metrics["market_cap"] == 2_900_000_000_000
    assert metrics["forward_eps"] == 10.0
    assert metrics["forward_pe"] == 20.2
    assert metrics["fundamentals_as_of_dates"]["market_cap"] == "2026-04-20"
    assert metrics["fundamentals_sources"]["market_cap"] == runner.NASDAQ_US_FUNDAMENTALS_SOURCE


def test_fundamental_fallback_repairs_partial_full_provider_response(tmp_path: Path) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    partial_live = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source="yfinance",
        metrics={
            "last_close": 202.0,
            "rsi_14": 60.0,
            "market_cap": None,
            "forward_eps": None,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    cached = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 20),
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"forward_eps": "NTM"},
            "market_cap": 2_900_000_000_000,
            "forward_eps": 10.0,
        },
        retrieved_at=datetime(2026, 4, 20, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=partial_live, earnings=None)

    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_valuation(conn, cached)
        result = _apply_fundamental_fallbacks(conn, [item], date(2026, 4, 28))[0]

    assert result.valuation.metrics["last_close"] == 202.0
    assert result.valuation.metrics["market_cap"] == 2_900_000_000_000
    assert result.valuation.metrics["forward_eps"] == 10.0
    assert result.valuation.metrics["forward_pe"] == 20.2


def test_fundamental_fallback_rejects_old_cached_fields(tmp_path: Path) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    fresh_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={"last_close": 202.0, "market_cap": None},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    old = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 2, 1),
        source="yfinance",
        metrics={"market_cap": 2_000_000_000_000},
        retrieved_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=fresh_price, earnings=None)

    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_valuation(conn, old)
        result = _apply_fundamental_fallbacks(conn, [item], date(2026, 4, 28))[0]

    assert result.valuation is not None
    assert result.valuation.metrics["market_cap"] is None
    assert "fundamentals_as_of_dates" not in result.valuation.metrics


def test_fundamental_fallback_expires_old_forward_estimates_before_reported_basics(tmp_path: Path) -> None:
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA")
    fresh_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source=runner.NASDAQ_US_PRICE_SOURCE,
        metrics={"last_close": 202.0, "market_cap": None, "forward_eps": None},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    cached = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 1),
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"forward_eps": "NTM"},
            "market_cap": 2_000_000_000_000,
            "forward_eps": 10.0,
        },
        retrieved_at=datetime(2026, 4, 1, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=fresh_price, earnings=None)

    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_valuation(conn, cached)
        result = _apply_fundamental_fallbacks(conn, [item], date(2026, 4, 28))[0]

    assert result.valuation is not None
    assert result.valuation.metrics["market_cap"] == 2_000_000_000_000
    assert result.valuation.metrics["forward_eps"] is None


def test_fundamental_fallback_merges_dated_cache_with_taiwan_official_price(tmp_path: Path) -> None:
    ticker = TickerConfig(
        symbol="2330.TW",
        company_name="台積電",
        market="twse",
        currency="TWD",
    )
    official_price = ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=date(2026, 4, 28),
        source=runner.TAIWAN_OFFICIAL_PRICE_SOURCE,
        metrics={"last_close": 1000.0, "market_cap": None, "ttm_eps": None, "forward_eps": None},
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    cached = ValuationSnapshot(
        ticker=ticker.symbol,
        as_of_date=date(2026, 4, 20),
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM"},
            "market_cap": 25_000_000_000_000,
            "ttm_eps": 30.0,
            "forward_eps": 100.0,
        },
        retrieved_at=datetime(2026, 4, 20, tzinfo=timezone.utc),
    )
    item = TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=official_price, earnings=None)

    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_valuation(conn, cached)
        result = _apply_fundamental_fallbacks(conn, [item], date(2026, 4, 28))[0]

    assert result.valuation is not None
    assert result.valuation.metrics["last_close"] == 1000.0
    assert result.valuation.metrics["market_cap"] == 25_000_000_000_000
    assert result.valuation.metrics["forward_pe"] == 10.0
    assert result.valuation.metrics["fundamentals_as_of_dates"]["forward_eps"] == "2026-04-20"


def test_yahoo_health_check_rejects_rate_limited_response(monkeypatch) -> None:
    monkeypatch.setattr(runner.socket, "getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, None)])
    monkeypatch.setattr(
        runner.requests,
        "get",
        lambda *_args, **_kwargs: type("Response", (), {"status_code": 429})(),
    )

    assert _ORIGINAL_YAHOO_HEALTH_CHECK() is False


def test_nasdaq_health_check_rejects_rate_limited_response(monkeypatch) -> None:
    monkeypatch.setattr(runner.socket, "getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, None)])
    monkeypatch.setattr(
        runner.requests,
        "get",
        lambda *_args, **_kwargs: type("Response", (), {"status_code": 429})(),
    )

    assert _ORIGINAL_NASDAQ_HEALTH_CHECK() is False

def _sentiment() -> MarketSentiment:
    return MarketSentiment(
        score=50,
        label="Neutral",
        source="test",
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )


def _premarket() -> PremarketSnapshot:
    return PremarketSnapshot(
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )


def _market_context() -> MarketContext:
    return MarketContext(retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc))


def _write_config(tmp_path: Path) -> Path:
    config = tmp_path / "watchlist.yaml"
    config.write_text(CONFIG_BODY, encoding="utf-8")
    return config


def test_apply_plan_defaults_seeds_from_yaml() -> None:
    tickers = [
        TickerConfig(
            symbol="NVDA",
            company_name="NVIDIA Corporation",
            plan=InvestmentPlan(bull_case="AI capex", stop_loss="Close below 50MA"),
        )
    ]
    merged = _apply_plan_defaults({}, tickers)
    assert merged["NVDA"].bull_case == "AI capex"
    assert merged["NVDA"].stop_loss == "Close below 50MA"
    assert merged["NVDA"].bear_case == ""


def test_apply_plan_defaults_seeds_research_defaults_from_yaml() -> None:
    tickers = [
        TickerConfig(
            symbol="NVDA",
            company_name="NVIDIA Corporation",
            research=ResearchDefaults(
                thesis_state="active",
                thesis_trigger="execution",
                thesis_text="AI data-center execution.",
                revisit_date=date(2026, 6, 4),
            ),
        )
    ]
    merged = _apply_plan_defaults({}, tickers)
    assert merged["NVDA"].thesis_state == "active"
    assert merged["NVDA"].thesis_trigger == "execution"
    assert merged["NVDA"].thesis_text == "AI data-center execution."
    assert merged["NVDA"].revisit_date == date(2026, 6, 4)


def test_apply_plan_defaults_db_overrides_yaml() -> None:
    tickers = [
        TickerConfig(
            symbol="NVDA",
            company_name="NVIDIA Corporation",
            plan=InvestmentPlan(bull_case="YAML bull", bear_case="YAML bear"),
            research=ResearchDefaults(thesis_state="active", thesis_trigger="execution"),
        )
    ]
    states = {"NVDA": TickerResearchState(ticker="NVDA", bull_case="DB bull", thesis_state="weakening")}
    merged = _apply_plan_defaults(states, tickers)
    # Existing DB rows also own intentionally empty fields.
    assert merged["NVDA"].bull_case == "DB bull"
    assert merged["NVDA"].bear_case == ""
    assert merged["NVDA"].thesis_state == "weakening"
    assert merged["NVDA"].thesis_trigger == ""


def test_apply_plan_defaults_ignores_empty_plan() -> None:
    tickers = [TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation")]
    states = {"NVDA": TickerResearchState(ticker="NVDA", note="keep me")}
    merged = _apply_plan_defaults(states, tickers)
    assert merged["NVDA"].note == "keep me"
    assert merged["NVDA"].bull_case == ""


def test_apply_position_overrides_merges_research_state_position() -> None:
    tickers = [
        TickerConfig(
            symbol="NVDA",
            company_name="NVIDIA Corporation",
            position=PositionConfig(status="watchlist", portfolio_weight=2.0),
        )
    ]
    states = {
        "NVDA": TickerResearchState(
            ticker="NVDA",
            position=PositionConfig(status="holding", shares=10.0, avg_cost=120.0),
        )
    }

    merged = _apply_position_overrides(tickers, states)

    assert merged[0].position.status == "holding"
    assert merged[0].position.shares == 10.0
    assert merged[0].position.avg_cost == 120.0
    assert merged[0].position.portfolio_weight == 2.0


def test_run_daily_writes_report_and_db(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    output_dir = tmp_path / "reports"
    db_path = tmp_path / "stock.sqlite3"

    news_cutoffs: list[datetime] = []

    def fake_fetch_for_ticker(self, ticker, lookback_days, max_articles, as_of=None):
        news_cutoffs.append(as_of)
        return [], []

    monkeypatch.setattr(
        "stock_daily_research.runner.GoogleNewsRssProvider.fetch_for_ticker",
        fake_fetch_for_ticker,
    )

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=output_dir,
        db_path=db_path,
        fetch_news=True,
        fetch_valuation=False,
        fetch_macro=False,
        notify_telegram=False,
    )

    assert (output_dir / '2026' / '04' / '2026-04-28.md').exists()
    assert (output_dir / '2026' / '04' / '2026-04-28.html').exists()
    assert db_path.exists()
    assert report.report_date == date(2026, 4, 28)
    assert len(report.ticker_reports) == 1
    assert news_cutoffs == [datetime(2026, 4, 28, 23, 59, 59, 999999, tzinfo=timezone.utc)]


def test_run_daily_records_valuation_failure_as_warning(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)

    def boom_valuation(_ticker):
        raise RuntimeError("yfinance offline")

    earnings_calls: list[str] = []

    def boom_earnings(_ticker):
        earnings_calls.append(_ticker.symbol)
        raise RuntimeError("no earnings")

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", boom_valuation)
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", boom_earnings)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_sentiment", _sentiment)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_context", _market_context)
    monkeypatch.setattr("stock_daily_research.runner.fetch_overnight_premarket", lambda *_args, **_kwargs: _premarket())

    report = run_daily(
        config_path=config_path,
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "stock.sqlite3",
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
    )

    warnings = report.ticker_reports[0].warnings
    assert any("估值資料取得失敗" in w for w in warnings)
    assert earnings_calls == ["NVDA"]
    assert any("財報日期暫時無法取得" in w for w in warnings)


def test_run_daily_uses_last_good_valuation_when_current_fetch_is_empty(tmp_path: Path, monkeypatch) -> None:
    class CurrentTestDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 4, 28, 8, 0, tzinfo=tz)
    monkeypatch.setattr(runner, "datetime", CurrentTestDateTime)
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    previous = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source="yfinance",
        metrics={"last_close": 100.0, "market_cap": 123_000_000, "trailing_pe": 25.5},
        retrieved_at=datetime(2026, 4, 27, 8, 0, tzinfo=timezone.utc),
    )
    previous_report = DailyReport(
        report_date=date(2026, 4, 27),
        generated_at=datetime(2026, 4, 27, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[],
                x_signals=[],
                valuation=previous,
                earnings=None,
            )
        ],
    )
    with init_db(db_path) as conn:
        save_report(conn, previous_report)

    calls = []
    def empty_valuation(_ticker):
        calls.append(_ticker.symbol)
        return ValuationSnapshot(
            ticker="NVDA",
            as_of_date=date(2026, 4, 28),
            source="yfinance",
            metrics={"market_cap": None, "trailing_pe": None},
            retrieved_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
        )

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", empty_valuation)
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", lambda _ticker: None)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_sentiment", _sentiment)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_context", _market_context)
    monkeypatch.setattr("stock_daily_research.runner.fetch_overnight_premarket", lambda *_args, **_kwargs: _premarket())

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
    )

    ticker_report = report.ticker_reports[0]
    assert calls == ["NVDA"], "the test must actually exercise a current empty provider response"
    assert ticker_report.valuation is not None
    assert ticker_report.valuation.as_of_date == date(2026, 4, 27)
    assert ticker_report.valuation.metrics["market_cap"] == 123_000_000
    assert any("Valuation fallback used" in warning for warning in ticker_report.warnings)


def test_run_daily_rejects_stale_price_fallback_after_provider_outage(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    stale = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 20),
        source="yfinance",
        metrics={"last_close": 100.0, "price_history_as_of_date": "2026-04-20"},
        retrieved_at=datetime(2026, 4, 20, 8, 0, tzinfo=timezone.utc),
    )
    with init_db(db_path) as conn:
        save_report(
            conn,
            DailyReport(
                report_date=date(2026, 4, 20),
                generated_at=datetime(2026, 4, 20, 8, 0, tzinfo=timezone.utc),
                ticker_reports=[
                    TickerReport(
                        ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                        articles=[],
                        x_signals=[],
                        valuation=stale,
                        earnings=None,
                    )
                ],
            ),
        )

    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(
        runner,
        "fetch_nasdaq_us_price_valuation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("Nasdaq unavailable")),
    )
    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
        fetch_taiwan_data=False,
    )

    item = report.ticker_reports[0]
    assert item.valuation is None
    assert any("估值備援資料已過期" in warning for warning in item.warnings)


def test_run_daily_derives_revenue_revisions_from_valuation_history(tmp_path: Path, monkeypatch, friday_after_us_close) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    today = friday_after_us_close.date()
    previous_date = today - timedelta(days=30)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    previous = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=previous_date,
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {"next_fy_revenue": "NEXT_FY", "next_q_revenue": "NEXT_QUARTER"},
            "metric_period_ends": {"next_fy_revenue": "2027-12-31", "next_q_revenue": "2027-03-31"},
            "next_fy_revenue": 100.0,
            "next_q_revenue": 50.0,
        },
        retrieved_at=datetime.combine(previous_date, datetime.min.time(), tzinfo=timezone.utc),
    )
    previous_report = DailyReport(
        report_date=previous_date,
        generated_at=datetime.combine(previous_date, datetime.min.time(), tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[],
                x_signals=[],
                valuation=previous,
                earnings=None,
            )
        ],
    )
    with init_db(db_path) as conn:
        save_report(conn, previous_report)

    def current_valuation(_ticker):
        return ValuationSnapshot(
            ticker="NVDA",
            as_of_date=today,
            source="yfinance",
            metrics={
                "period_schema_version": 1,
                "metric_periods": {"next_fy_revenue": "NEXT_FY", "next_q_revenue": "NEXT_QUARTER"},
                "metric_period_ends": {"next_fy_revenue": "2027-12-31", "next_q_revenue": "2027-03-31"},
                "last_close": 900.0,
                "next_fy_revenue": 110.0,
                "next_q_revenue": 55.0,
            },
            retrieved_at=datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc),
        )

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", current_valuation)
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", lambda _ticker: None)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_sentiment", _sentiment)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_context", _market_context)
    monkeypatch.setattr("stock_daily_research.runner.fetch_overnight_premarket", lambda *_args, **_kwargs: _premarket())

    report = run_daily(
        config_path=config_path,
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
    )

    metrics = report.ticker_reports[0].valuation.metrics
    assert metrics["fy1_revenue_revision_30d"] == 10.0
    assert metrics["next_q_revenue_revision_30d"] == 10.0


def test_run_daily_records_skipped_fetches_as_global_warnings(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)

    report = run_daily(
        config_path=config_path,
        report_date=date(2026, 4, 28),
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "stock.sqlite3",
        fetch_news=False,
        fetch_valuation=False,
        fetch_macro=False,
    )

    assert "News fetching skipped by --no-news." in report.warnings
    assert "Valuation and earnings fetching skipped by --no-valuation." in report.warnings
    assert "Macro calendar fetching skipped by --no-macro." in report.warnings


def test_has_usable_valuation_requires_last_close() -> None:
    assert _has_usable_valuation({"last_close": 150.0, "trailing_pe": None}) is True
    assert _has_usable_valuation({"last_close": None, "trailing_pe": 25.0}) is False
    assert _has_usable_valuation({"last_close": None}) is False
    assert _has_usable_valuation({}) is False


def test_valuation_retry_succeeds_on_third_attempt(tmp_path: Path, monkeypatch, friday_after_us_close) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    today = friday_after_us_close.date()
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    attempts = {"count": 0}

    def flaky_valuation(_ticker):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise RuntimeError("transient error")
        return ValuationSnapshot(
            ticker="NVDA",
            as_of_date=today,
            source="yfinance",
            metrics={"last_close": 900.0},
            retrieved_at=datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc),
        )

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", flaky_valuation)
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", lambda _: None)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_sentiment", _sentiment)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_context", _market_context)
    monkeypatch.setattr("stock_daily_research.runner.fetch_overnight_premarket", lambda *_a, **_k: _premarket())
    monkeypatch.setattr("stock_daily_research.runner.time.sleep", lambda _: None)

    report = run_daily(
        config_path=config_path,
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
    )

    assert attempts["count"] == 3
    assert report.ticker_reports[0].valuation is not None
    warnings_text = " ".join(report.ticker_reports[0].warnings)
    assert "failed" not in warnings_text


def test_valuation_all_retries_exhausted_produces_warning(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "stock.sqlite3"
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", lambda _: (_ for _ in ()).throw(RuntimeError("always fails")))
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", lambda _: None)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_sentiment", _sentiment)
    monkeypatch.setattr("stock_daily_research.runner.fetch_market_context", _market_context)
    monkeypatch.setattr("stock_daily_research.runner.fetch_overnight_premarket", lambda *_a, **_k: _premarket())
    monkeypatch.setattr("stock_daily_research.runner.time.sleep", lambda _: None)

    report = run_daily(
        config_path=config_path,
        output_dir=tmp_path / "reports",
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=True,
        fetch_macro=False,
    )

    warnings_text = " ".join(report.ticker_reports[0].warnings)
    assert "估值資料取得失敗" in warnings_text


def test_fetch_one_ticker_skips_earnings_fetch_for_crypto(monkeypatch) -> None:
    snapshot = ValuationSnapshot(
        ticker="BTC-USD",
        as_of_date=date(2026, 4, 28),
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {},
            "unverified_period_fields": [],
            "last_close": 60000.0,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", lambda _t: snapshot)

    def boom_earnings(_ticker):
        raise AssertionError("earnings-date fetch should be skipped for crypto")

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", boom_earnings)

    ticker = TickerConfig(symbol="BTC-USD", company_name="Bitcoin", market="crypto")
    result = _fetch_one_ticker(
        ticker,
        news_provider=None,
        signals=[],
        fetch_news=False,
        fetch_valuation=True,
        lookback_days=3,
        max_articles=5,
    )

    assert result.valuation == snapshot
    assert result.earnings is None
    assert result.warnings == []

def test_fetch_one_ticker_skips_earnings_fetch_for_etf(monkeypatch) -> None:
    snapshot = ValuationSnapshot(
        ticker="0050.TW",
        as_of_date=date(2026, 4, 28),
        source="yfinance",
        metrics={
            "period_schema_version": 1,
            "metric_periods": {},
            "unverified_period_fields": [],
            "last_close": 52.4,
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )
    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_valuation", lambda _ticker: snapshot)

    def boom_earnings(_ticker):
        raise AssertionError("earnings-date fetch should be skipped for ETFs")

    monkeypatch.setattr("stock_daily_research.runner.fetch_yfinance_earnings_date", boom_earnings)

    ticker = TickerConfig(
        symbol="0050.TW",
        company_name="元大台灣50",
        market="twse",
        has_fundamentals=False,
    )
    result = _fetch_one_ticker(
        ticker,
        news_provider=None,
        signals=[],
        fetch_news=False,
        fetch_valuation=True,
        lookback_days=3,
        max_articles=5,
    )

    assert result.valuation == snapshot
    assert result.earnings is None
    assert result.warnings == []


def test_run_daily_persists_and_reuses_taiwan_margin_overview(tmp_path: Path, monkeypatch) -> None:
    from stock_daily_research.models import (
        TaiwanFuturesPosition,
        TaiwanInstitutionalMarketSnapshot,
        TaiwanMarketOverview,
        TaiwanMarketPulseSnapshot,
        TaiwanMarketStockSnapshot,
    )
    from stock_daily_research.storage import load_latest_taiwan_market_overview
    from stock_daily_research.storage import (
        load_latest_taiwan_market_pulse,
        load_latest_taiwan_market_stocks,
    )
    from stock_daily_research.taiwan_market import TaiwanMarketFetchResult
    from stock_daily_research.taifex import TaifexFetchResult

    config_path = tmp_path / "watchlist.yaml"
    config_path.write_text(
        """
settings:
  report_timezone: UTC
tickers:
  - symbol: 2330.TW
    company_name: Taiwan Semiconductor Manufacturing
    market: twse
    currency: TWD
""".strip(),
        encoding="utf-8",
    )
    db_path = tmp_path / "stock.sqlite3"
    output_dir = tmp_path / "reports"
    overview = TaiwanMarketOverview(
        as_of_date=date(2026, 7, 28),
        margin_maintenance_ratio_estimate=163.08,
        collateral_value_thousand_twd=889_641_682.48,
        financing_balance_thousand_twd=545_534_811.0,
        previous_financing_balance_thousand_twd=568_663_408.0,
        priced_margin_units=9_094_733.0,
        total_margin_units=9_096_008.0,
        price_coverage_pct=99.99,
        priced_security_count=1_218,
        margin_security_count=1_223,
        source="TWSE MI_MARGN / MI_INDEX",
        retrieved_at=datetime.now(timezone.utc).replace(microsecond=0),
    )

    institutional = [
        TaiwanInstitutionalMarketSnapshot(
            as_of_date=date(2026, 7, 28),
            market=market,
            foreign_net_twd=foreign,
            investment_trust_net_twd=1_000_000_000.0,
            dealer_net_twd=-500_000_000.0,
            total_net_twd=foreign + 500_000_000.0,
            source=source,
            retrieved_at=overview.retrieved_at,
        )
        for market, foreign, source in (
            ("twse", 10_000_000_000.0, "TWSE BFI82U"),
            ("tpex", -1_000_000_000.0, "TPEx 3insti_summary"),
        )
    ]
    futures = [
        TaiwanFuturesPosition(
            as_of_date=date(2026, 7, 28) - timedelta(days=offset),
            contract_code="TX",
            institution="foreign",
            trading_long=1_000,
            trading_short=1_200,
            trading_net=-200,
            open_interest_long=10_000,
            open_interest_short=90_000 - offset * 1_000,
            open_interest_net=-80_000 + offset * 1_000,
            source="TAIFEX",
            retrieved_at=overview.retrieved_at,
        )
        for offset in range(5)
    ]

    market_pulse = [
        TaiwanMarketPulseSnapshot(
            as_of_date=date(2026, 7, 28),
            market="twse",
            index_name="TAIEX",
            index_close=24_000.0,
            index_change_pct=1.0,
            turnover_twd=500_000_000_000.0,
            advancers=600,
            decliners=300,
            unchanged=100,
            limit_up=20,
            limit_down=5,
            source="TWSE MI_INDEX",
            retrieved_at=overview.retrieved_at,
        )
    ]
    market_stocks = [
        TaiwanMarketStockSnapshot(
            as_of_date=date(2026, 7, 28) - timedelta(days=offset),
            market="twse",
            symbol="2330.TW",
            company_name="TSMC",
            industry_code="24",
            industry_name="Semiconductor",
            close=1_000.0 - offset * 10,
            change_pct=1.0,
            trading_shares=10_000_000.0,
            turnover_twd=10_000_000_000.0,
            foreign_net_shares=2_000_000.0 if offset == 0 else None,
            investment_trust_net_shares=100_000.0 if offset == 0 else None,
            dealer_net_shares=-50_000.0 if offset == 0 else None,
            institutional_net_shares=2_050_000.0 if offset == 0 else None,
            source="TWSE official",
            retrieved_at=overview.retrieved_at,
        )
        for offset in range(6)
    ]

    overview_fetch_flags: list[bool] = []
    institutional_fetch_flags: list[bool] = []
    pulse_fetch_flags: list[bool] = []
    taifex_fetch_dates: list[date] = []

    def fake_fetch(self, tickers, report_date):
        overview_fetch_flags.append(self.include_market_overview)
        institutional_fetch_flags.append(self.include_institutional_market)
        pulse_fetch_flags.append(self.include_market_pulse)
        return TaiwanMarketFetchResult(
            snapshots={},
            overview=overview if self.include_market_overview else None,
            institutional_market=(
                institutional if self.include_institutional_market else []
            ),
            market_pulse=market_pulse if self.include_market_pulse else [],
            market_stocks=market_stocks if self.include_market_pulse else [],
            warnings=[],
        )

    def fake_taifex_fetch(self, report_date, *, history_sessions=5):
        taifex_fetch_dates.append(report_date)
        assert history_sessions == 5
        return TaifexFetchResult(positions=futures, warnings=[])



    monkeypatch.setattr(
        "stock_daily_research.runner.TaiwanMarketDataProvider.fetch",
        fake_fetch,
    )
    monkeypatch.setattr(
        "stock_daily_research.runner.TaifexInstitutionalProvider.fetch",
        fake_taifex_fetch,
    )

    first = run_daily(
        config_path=config_path,
        report_date=date(2026, 7, 29),
        output_dir=output_dir,
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=False,
        fetch_macro=False,
        progress=False,
    )
    second = run_daily(
        config_path=config_path,
        report_date=date(2026, 7, 29),
        output_dir=output_dir,
        db_path=db_path,
        fetch_news=False,
        fetch_valuation=False,
        fetch_macro=False,
        progress=False,
    )

    with init_db(db_path) as conn:
        cached = load_latest_taiwan_market_overview(
            conn,
            before_or_on=date(2026, 7, 29),
        )

        cached_pulse = load_latest_taiwan_market_pulse(
            conn,
            before_or_on=date(2026, 7, 29),
        )
        cached_stocks = load_latest_taiwan_market_stocks(
            conn,
            before_or_on=date(2026, 7, 29),
        )
    html = (output_dir / "2026" / "07" / "2026-07-29.html").read_text(
        encoding="utf-8"
    )
    assert first.taiwan_market_overview == overview
    assert second.taiwan_market_overview == overview
    assert cached == overview
    assert overview_fetch_flags == [True, False]
    assert institutional_fetch_flags == [True, False]
    assert pulse_fetch_flags == [True, False]
    assert first.taiwan_market_pulse == market_pulse
    assert second.taiwan_market_pulse == market_pulse
    assert cached_pulse == market_pulse
    assert first.taiwan_market_stocks == market_stocks
    assert cached_stocks == market_stocks
    assert first.taiwan_institutional_market == institutional
    assert second.taiwan_institutional_market == institutional
    assert len(first.taiwan_futures_positions) == 5
    assert len(second.taiwan_futures_positions) == 5
    assert taifex_fetch_dates == [date(2026, 7, 29)]
    assert "+90.0 \u5104\u5143" in html
    assert "163.1%" in html
    assert "\u4e0a\u5e02\u5927\u76e4\u878d\u8cc7\u7dad\u6301\u7387" in html
    assert "\u53f0\u80a1\u5e02\u5834\u8108\u52d5" in html
