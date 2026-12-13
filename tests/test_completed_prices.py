from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest
import requests

from stock_daily_research.models import TickerConfig, TickerReport, ValuationSnapshot
from stock_daily_research.storage import init_db, save_valuation
from stock_daily_research.valuation import last_completed_daily_date, fetch_technical_indicators


@pytest.mark.parametrize("market,instant,expected", [
    ("us", "2026-11-05T20:59:00+00:00", "2026-11-04"),
    ("us", "2026-11-05T21:00:00+00:00", "2026-11-05"),
    ("us", "2026-07-10T19:59:00+00:00", "2026-07-09"),
    ("us", "2026-07-10T20:00:00+00:00", "2026-07-10"),
    ("twse", "2026-11-05T05:29:00+00:00", "2026-11-04"),
    ("tpex", "2026-11-05T05:30:00+00:00", "2026-11-05"),
    ("crypto", "2026-11-05T23:59:59+00:00", "2026-11-04"),
    ("crypto", "2026-11-06T00:00:00+00:00", "2026-11-05"),
])
def test_daily_close_cutoffs_observe_exchange_timezone(market, instant, expected):
    assert last_completed_daily_date(market, datetime.fromisoformat(instant)) == date.fromisoformat(expected)


def history():
    return pd.DataFrame({"Open": [89., 99., 999.], "High": [91., 105., 1200.],
                         "Low": [88., 98., 900.], "Close": [90., 100., 1000.],
                         "Adj Close": [45., 50., 500.], "Volume": [100., 200., 300.]},
                         index=pd.to_datetime(["2026-11-03", "2026-11-04", "2026-11-05"]))


def test_primary_quote_is_completed_traded_close_not_intraday_info(monkeypatch):
    import stock_daily_research.valuation as provider
    at = datetime(2026, 11, 5, 17, tzinfo=timezone.utc)  # Noon New York, next Taipei date.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return at
    class Ticker:
        def history(self, **kwargs):
            assert kwargs["auto_adjust"] is False
            return history()
    monkeypatch.setattr(provider, "datetime", Clock)
    monkeypatch.setattr(provider.yf, "Ticker", lambda _: Ticker())
    monkeypatch.setattr(provider, "_safe_info", lambda _: {"regularMarketPrice": 1234, "regularMarketPreviousClose": 100,
        "trailingEps": 5., "forwardEps": 10., "trailingPE": 246.8, "forwardPE": 123.4})
    monkeypatch.setattr(provider, "fetch_yfinance_analyst_targets", lambda *a: {})
    monkeypatch.setattr(provider, "fetch_yfinance_eps_metrics", lambda *a: {})
    result = provider._fetch_yfinance_valuation(TickerConfig("META", "Meta"))
    assert result.metrics["last_close"] == 100
    assert result.metrics["previous_close"] == 90
    assert result.metrics["price_history_as_of_date"] == "2026-11-04"
    assert result.metrics["fifty_two_week_high"] == 105
    assert result.metrics["chart_close_60"] == [45, 50]
    assert result.metrics["price_basis"] == "completed_daily_close"
    assert result.metrics["trailing_pe"] == 20
    # The quote's forwardEps/forwardPE do not identify an NTM period.
    assert result.metrics["forward_eps"] is None
    assert result.metrics["forward_pe"] is None


def test_missing_history_cannot_turn_info_price_into_confirmed_close(monkeypatch):
    import stock_daily_research.valuation as provider
    class Ticker:
        def history(self, **kwargs): return pd.DataFrame()
    monkeypatch.setattr(provider.yf, "Ticker", lambda _: Ticker())
    monkeypatch.setattr(provider, "_safe_info", lambda _: {"regularMarketPrice": 999})
    monkeypatch.setattr(provider, "fetch_yfinance_analyst_targets", lambda *a: {})
    monkeypatch.setattr(provider, "fetch_yfinance_eps_metrics", lambda *a: {})
    result = provider._fetch_yfinance_valuation(TickerConfig("META", "Meta"))
    assert result.metrics["last_close"] is None


def test_crypto_history_excludes_current_utc_candle():
    class Ticker:
        def history(self, **kwargs): return history().tz_localize("UTC")
    metrics = fetch_technical_indicators(Ticker(), market="crypto", as_of=datetime(2026,11,5,23,tzinfo=timezone.utc))
    assert metrics["last_close"] == 100
    assert metrics["price_history_as_of_date"] == "2026-11-04"


def test_provider_placeholder_after_close_retains_last_valid_session():
    class Ticker:
        def history(self, **kwargs):
            data = history()
            data.loc[pd.Timestamp("2026-11-05"), "Close"] = float("nan")
            return data
    metrics = fetch_technical_indicators(Ticker(), market="us", as_of=datetime(2026,11,6,1,tzinfo=timezone.utc))
    assert metrics["last_close"] == 100
    assert metrics["price_history_as_of_date"] == "2026-11-04"


def test_report_shows_actual_price_date_without_substituting_report_date():
    from stock_daily_research.report import price_provenance, render_html_report
    from stock_daily_research.models import DailyReport
    at = datetime(2026,11,6,1,tzinfo=timezone.utc)
    snapshot = ValuationSnapshot("META", date(2026,11,6), "Source", {
        "last_close": 100, "price_history_as_of_date": "2026-11-04T00:00:00"}, at)
    row = TickerReport(TickerConfig("META", "Meta"), [], [], snapshot, None)
    assert price_provenance(row) == "價格日 2026-11-04 · Source"
    html = render_html_report(DailyReport(date(2026,11,6), at, [row]))
    assert 'class="muted price-asof">價格日 2026-11-04 · Source' in html
    unknown = replace(row, valuation=replace(snapshot, metrics={"last_close": 100}))
    assert price_provenance(unknown) == "價格日期未確認 · Source"


def test_legacy_open_candle_is_not_replayed_from_cache(tmp_path):
    from stock_daily_research.runner import _apply_valuation_fallbacks
    ticker = TickerConfig("META", "Meta")
    at = datetime(2026, 11, 5, 17, tzinfo=timezone.utc)
    valid = ValuationSnapshot("META", date(2026,11,4), "yfinance",
                              {"last_close": 100, "price_history_as_of_date": "2026-11-04"}, at)
    pending = replace(valid, as_of_date=date(2026,11,5), metrics={"last_close": 999, "price_history_as_of_date": "2026-11-05"})
    with init_db(tmp_path/"db.sqlite3") as conn:
        save_valuation(conn, valid)
        save_valuation(conn, pending)
        result = _apply_valuation_fallbacks(conn, [TickerReport(ticker, [], [], None, None)], date(2026,11,6), known_at=at)[0]
        assert result.valuation.metrics["last_close"] == 100


def test_latest_verified_cache_beats_lagging_source_with_newer_snapshot_label(tmp_path):
    from stock_daily_research.runner import _apply_valuation_fallbacks

    ticker = TickerConfig("AVGO", "Broadcom")
    at = datetime.fromisoformat("2026-12-12T08:00:00+08:00")
    lagging = ValuationSnapshot(
        "AVGO", at.date(), "yfinance",
        {"last_close": 100, "price_history_as_of_date": "2026-12-10", "market_cap": 2e9},
        at,
    )
    fresh = ValuationSnapshot(
        "AVGO", date(2026, 12, 11), "Nasdaq",
        {"last_close": 106, "price_history_as_of_date": "2026-12-11", "price_history_complete": True},
        at - timedelta(hours=1),
    )
    pending = replace(lagging, source="partial", metrics={
        "last_close": 123, "price_history_as_of_date": "2026-12-11", "price_history_complete": False,
    })
    with init_db(tmp_path / "db.sqlite3") as conn:
        for snapshot in (lagging, fresh, pending):
            save_valuation(conn, snapshot)
        for incoming in (None, lagging, pending):
            result, = _apply_valuation_fallbacks(
                conn, [TickerReport(ticker, [], [], incoming, None)], at.date(), known_at=at,
            )
            assert result.valuation.source == "Nasdaq"
            assert result.valuation.metrics["last_close"] == 106
            if incoming is lagging:
                assert result.valuation.metrics["fundamentals_as_of_dates"]["market_cap"] == "2026-12-12"


def test_coinbase_failure_uses_independent_kraken_without_fundamentals(monkeypatch):
    import stock_daily_research.runner as runner
    ticker = TickerConfig("BTC-USD", "Bitcoin", market="crypto", has_fundamentals=False)
    expected = ValuationSnapshot("BTC-USD", date(2026,11,4), runner.KRAKEN_CRYPTO_PRICE_SOURCE,
                                 {"last_close": 100, "rsi_14": 50}, datetime(2026,11,5,tzinfo=timezone.utc))
    monkeypatch.setattr(runner, "fetch_coinbase_crypto_price_valuation", lambda *a, **kw: (_ for _ in ()).throw(requests.exceptions.SSLError("controlled certificate failure")))
    monkeypatch.setattr(runner, "fetch_kraken_crypto_price_valuation", lambda *a, **kw: expected)
    monkeypatch.setattr(runner, "fetch_nasdaq_us_fundamentals", lambda *a: (_ for _ in ()).throw(AssertionError("crypto has no company fundamentals")))
    result = runner._fetch_one_ticker(ticker, news_provider=None, signals=[], fetch_news=False, fetch_valuation=False,
        fetch_coinbase_crypto_price_fallback=True, lookback_days=3, max_articles=5)
    assert result.valuation == expected
    assert result.earnings is None
    assert any("Kraken" in warning for warning in result.warnings)


@pytest.mark.parametrize("name", ["_yahoo_finance_available", "_nasdaq_finance_available"])
def test_provider_health_checks_use_http_not_local_dns(monkeypatch, name):
    import stock_daily_research.runner as runner
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror("controlled local DNS failure")))
    seen = []
    def get(*a, **kw):
        seen.append(kw)
        return type("Response", (), {"status_code": 200})()
    monkeypatch.setattr(runner.requests, "get", get)
    assert getattr(runner, name)() is True
    assert len(seen) == 1 and seen[0]["timeout"] == 4


@pytest.mark.parametrize("instant,price_day,rsi,version,needed", [
    ("2026-11-06T09:00:00+08:00", "2026-11-05", 50, 5, False),
    ("2026-11-06T09:00:00+08:00", "2026-11-04", 50, 5, True),
    ("2026-11-06T09:00:00+08:00", "2026-11-05", None, 5, True),
    ("2026-11-06T09:00:00+08:00", "2026-11-05", 50, 4, True),
    ("2026-11-06T09:00:00+08:00", "2026-11-05", 50, 3, True),
    ("2026-11-08T09:00:00+08:00", "2026-11-06", 50, 5, False),
    ("2026-11-09T09:00:00+08:00", "2026-11-06", 50, 5, False),
    ("2026-11-09T14:00:00+08:00", "2026-11-06", 50, 5, True),
])
def test_etf_quote_repair_has_its_own_cache_and_session_rules(tmp_path, instant, price_day, rsi, version, needed):
    from datetime import timedelta
    from stock_daily_research.market_sessions import is_market_session
    from stock_daily_research.runner import _needs_taiwan_etf_quote_history
    at = datetime.fromisoformat(instant)
    ticker = TickerConfig("00685L.TW", "ETF", market="twse", currency="TWD", has_fundamentals=False)
    dates = [date.fromisoformat(price_day) - timedelta(days=offset) for offset in range(40)]
    history = sorted(day.isoformat() for day in dates if is_market_session(day, "twse"))[-16:]
    snapshot = ValuationSnapshot(ticker.symbol, date.fromisoformat(price_day), "TWSE official test", {
        "last_close": 100, "price_history_as_of_date": price_day+"T00:00:00", "rsi_14": rsi,
        "technical_history_version": version, "chart_dates_60": history}, at)
    with init_db(tmp_path/"db.sqlite3") as conn:
        save_valuation(conn, snapshot)
        assert _needs_taiwan_etf_quote_history(conn, [TickerReport(ticker, [], [], None, None)], at.date(), at) is needed


def test_official_etf_quote_history_reaches_report_and_offline_cache(tmp_path, monkeypatch):
    import stock_daily_research.runner as runner
    from stock_daily_research.models import TaiwanMarketStockSnapshot
    from stock_daily_research.taiwan_market import TaiwanMarketFetchResult
    from datetime import timedelta
    at = datetime.fromisoformat("2026-11-06T09:00:00+08:00")
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return at.astimezone(tz) if tz else at.replace(tzinfo=None)
    tickers = [TickerConfig(symbol, "ETF", market="twse", currency="TWD", has_fundamentals=False)
               for symbol in ("0050.TW", "00685L.TW")]
    from stock_daily_research.market_sessions import is_market_session
    dates = [date(2026,11,5)-timedelta(days=offset) for offset in range(40)]
    sessions = sorted(day for day in dates if is_market_session(day, "twse"))[-21:]
    rows = [TaiwanMarketStockSnapshot(
        as_of_date=day, market="twse", symbol=ticker.symbol,
        company_name="ETF", industry_code="", industry_name="", close=50.+i, change_pct=1.,
        trading_shares=10000., turnover_twd=100000., foreign_net_shares=None, investment_trust_net_shares=None,
        dealer_net_shares=None, institutional_net_shares=None, source="TWSE MI_INDEX", retrieved_at=at)
        for ticker in tickers for i, day in enumerate(sessions)]
    observed = []
    class Provider:
        def __init__(self, **kwargs): observed.append(kwargs)
        def fetch(self, *args): return TaiwanMarketFetchResult({}, None, [], quote_history=rows)
    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(runner, "TaiwanMarketDataProvider", Provider)
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    monkeypatch.setattr(runner, "get_or_create_local_api_token", lambda: "test")
    monkeypatch.setattr(runner, "_fetch_all_tickers", lambda *a, **kw: [TickerReport(t, [], [], None, None) for t in tickers])
    monkeypatch.setattr(runner.TaifexInstitutionalProvider, "fetch", lambda *a, **kw: [])
    config = tmp_path/"watch.yaml"
    config.write_text("settings:\n  report_timezone: Asia/Taipei\ntickers:\n"+"".join(
        f"  - symbol: {t.symbol}\n    company_name: ETF\n    market: twse\n    has_fundamentals: false\n" for t in tickers))
    args = dict(config_path=config, db_path=tmp_path/"db.sqlite3", output_dir=tmp_path/"reports",
        fetch_news=False, fetch_macro=False, fetch_us_margin=False, progress=False)
    for report in (runner.run_daily(**args), runner.run_daily(**args, offline=True)):
        assert report.taiwan_market_stocks == []
        for row in report.ticker_reports:
            assert row.valuation.metrics["last_close"] == 70
            assert row.valuation.metrics["rsi_14"] == 100
            assert row.valuation.metrics["ttm_eps"] is None
            assert row.earnings is None
    assert observed[0]["include_market_pulse"] is True


def test_morning_cache_cannot_reuse_price_from_before_new_us_close(tmp_path, monkeypatch):
    import stock_daily_research.runner as runner
    import stock_daily_research.storage as storage
    at = datetime.fromisoformat("2026-11-06T08:00:00+08:00")
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return at.astimezone(tz) if tz else at.replace(tzinfo=None)
    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(storage, "datetime", Clock)
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_history_available", lambda: False)
    monkeypatch.setattr(runner, "get_or_create_local_api_token", lambda: "test")
    old = ValuationSnapshot("META", date(2026,11,5), "yfinance", {
        "last_close": 100, "price_history_as_of_date": "2026-11-04", "technical_history_version": 4,
        "chart_close_60": [90,100], "analyst_target_median": 120},
        datetime.fromisoformat("2026-11-06T04:55:00+08:00"))
    db = tmp_path/"db.sqlite3"
    with init_db(db) as conn: save_valuation(conn, old)
    seen = []
    def fetch(*a, **kw):
        seen.append(kw["prefetched_valuations"])
        return [TickerReport(TickerConfig("META", "Meta"), [], [], None, None)]
    monkeypatch.setattr(runner, "_fetch_all_tickers", fetch)
    config = tmp_path/"watch.yaml"
    config.write_text("settings:\n  report_timezone: Asia/Taipei\ntickers:\n  - symbol: META\n    company_name: Meta\n")
    report = runner.run_daily(config, db_path=db, output_dir=tmp_path/"reports", fetch_news=False,
        fetch_macro=False, fetch_taiwan_data=False, fetch_us_margin=False, progress=False)
    assert seen == [{}]
    assert any("最新完整交易日行情尚未取得" in warning for warning in report.warnings)
