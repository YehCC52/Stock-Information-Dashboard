from datetime import date, datetime, timedelta, timezone
from dataclasses import replace

import pytest

from stock_daily_research.models import TaiwanMarketStockSnapshot, TickerConfig, TickerReport, ValuationSnapshot
from stock_daily_research.runner import (
    TAIWAN_OFFICIAL_PRICE_SOURCE, _apply_taiwan_official_price_fallbacks,
    _cached_taiwan_quote_history, _contiguous_taiwan_dates,
    _validated_taiwan_official_technicals,
)
from stock_daily_research.storage import init_db, save_taiwan_market_stock_snapshot, load_fresh_taiwan_market_stocks, save_valuation
from stock_daily_research.taiwan_market import TaiwanMarketDataProvider, TPEX_STOCK_HISTORY_URL, _tpex_stock_month_history


NOW = datetime(2026, 11, 7, tzinfo=timezone.utc)


def stock(day, close=100.0, market="tpex", symbol="3264.TWO", retrieved=NOW):
    return TaiwanMarketStockSnapshot(day, market, symbol, "test", "24", "半導體", close, 1.0,
        1000.0, close * 1000, None, None, None, None, "official", retrieved)


# Explicit official-calendar dates around National Day and retrocession holiday.
SESSIONS = [date.fromisoformat(d) for d in [
    "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16", "2026-10-19",
    "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-27",
    "2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03",
    "2026-11-04", "2026-11-05", "2026-11-06",
]]


def test_fresh_latest_official_day_preserves_old_retrieval_history(tmp_path):
    with init_db(tmp_path / "cache.db") as conn:
        for day in SESSIONS:
            save_taiwan_market_stock_snapshot(conn, stock(day, retrieved=NOW if day == SESSIONS[-1] else NOW - timedelta(days=20)))
        # A recent fetch of an older day must not make an old latest-day row fresh.
        save_taiwan_market_stock_snapshot(conn, stock(SESSIONS[-1], market="twse", symbol="2330.TW", retrieved=NOW - timedelta(days=3)))
        save_taiwan_market_stock_snapshot(conn, stock(SESSIONS[0], market="twse", symbol="2330.TW"))
        rows = load_fresh_taiwan_market_stocks(conn, before_or_on=SESSIONS[-1], max_age_hours=10**6, session_limit=20)
        assert len(rows) == 20  # both markets are fresh with this intentionally broad clock
        # Force an absolute cutoff independent of this test machine's date.
        from stock_daily_research.storage import _load_taiwan_market_stocks
        rows = _load_taiwan_market_stocks(conn, before_or_on=SESSIONS[-1], cutoff=(NOW-timedelta(hours=4)).isoformat(), session_limit=20)
        assert [row.as_of_date for row in rows] == list(reversed(SESSIONS))
        assert {row.market for row in rows} == {"tpex"}


@pytest.mark.parametrize("market,symbol", [("twse", "2330.TW"), ("tpex", "3264.TWO")])
def test_sparse_official_rows_do_not_masquerade_as_rsi_sessions(market, symbol):
    ticker = TickerConfig(symbol, "test", market=market, currency="TWD")
    item = TickerReport(ticker, [], [], None, None)
    rows = [stock(day, 100+i, market, symbol) for i, day in enumerate(SESSIONS)]
    good = _apply_taiwan_official_price_fallbacks([item], rows, SESSIONS[-1])[0]
    assert good.valuation.metrics["rsi_14"] == 100
    assert good.valuation.metrics["price_history_sessions"] == 18
    # Missing 10/22 leaves only nine contiguous sessions, even with 17 total rows.
    rows = [row for row in rows if row.as_of_date != date(2026, 10, 22)]
    bad = _apply_taiwan_official_price_fallbacks([item], rows, SESSIONS[-1])[0]
    assert bad.valuation.metrics["rsi_14"] is None
    assert bad.valuation.metrics["last_close"] == 117
    assert bad.valuation.metrics["price_history_sessions"] == 9
    assert bad.valuation.metrics["chart_dates_60"][0] == "2026-10-27"


def test_completed_calendar_suffix_never_invents_unknown_years_or_holiday_bars(monkeypatch):
    # Exercise an unknown year even when the user's official 2027 cache exists.
    import stock_daily_research.market_sessions as sessions
    monkeypatch.setattr(sessions, "cached_exchange_year", lambda *_args: None)
    assert _contiguous_taiwan_dates([date(2027, 1, 4)], "tpex") == []
    assert _contiguous_taiwan_dates([date(2026, 10, 22), date(2026, 10, 23), date(2026, 10, 26), date(2026, 10, 27)], "twse") == [date(2026, 10, 22), date(2026, 10, 27)]


@pytest.mark.parametrize("closed,previous,resumed", [
    (date(2026,7,10),date(2026,7,9),date(2026,7,13)),
    (date(2026,10,23),date(2026,10,22),date(2026,10,27)),
])
def test_confirmed_typhoon_closures_preserve_previous_completed_taiwan_session(closed, previous, resumed):
    from stock_daily_research.market_sessions import latest_completed_session_day
    for market in ("twse", "tpex"):
        assert latest_completed_session_day(market, datetime(closed.year, closed.month, closed.day, 12, tzinfo=timezone.utc)) == previous
        assert _contiguous_taiwan_dates([previous, resumed], market) == [previous, resumed]


def test_cached_official_chart_survives_freshness_without_polluting_company_breadth(tmp_path):
    ticker = TickerConfig("3264.TWO", "test", market="tpex")
    metrics = {"technical_history_version": 4, "chart_dates_60": [day.isoformat() for day in SESSIONS],
        "chart_close_60": [100+i for i in range(18)], "chart_volume_60": [1000]*18}
    snapshot = ValuationSnapshot(ticker.symbol, SESSIONS[-1], TAIWAN_OFFICIAL_PRICE_SOURCE, metrics, NOW-timedelta(days=1))
    item = TickerReport(ticker, [], [], None, None)
    with init_db(tmp_path / "cache.db") as conn:
        save_valuation(conn, snapshot)
        rows = _cached_taiwan_quote_history(conn, [item], SESSIONS[-1])
    assert len(rows) == 18
    result = _apply_taiwan_official_price_fallbacks([item], rows, SESSIONS[-1])[0]
    assert result.valuation.metrics["rsi_14"] == 100
    assert result.valuation.retrieved_at == snapshot.retrieved_at


def test_legacy_cached_sparse_rsi_is_blocked_even_when_close_is_valid():
    ticker = TickerConfig("3264.TWO", "test", market="tpex")
    metrics = {"last_close": 117, "price_history_as_of_date": SESSIONS[-1].isoformat(),
        "chart_dates_60": [day.isoformat() for day in SESSIONS if day != date(2026,10,22)],
        "rsi_14": 99, "sma_10": 999, "technical_history_version": 4}
    original = TickerReport(ticker, [], [], ValuationSnapshot(ticker.symbol, SESSIONS[-1],
        TAIWAN_OFFICIAL_PRICE_SOURCE, metrics, NOW), None)
    sanitized = _validated_taiwan_official_technicals(original)
    assert sanitized.valuation.metrics["rsi_14"] is None
    assert sanitized.valuation.metrics["sma_10"] is None
    assert sanitized.valuation.metrics["last_close"] == 117
    assert sanitized.valuation.metrics["price_history_as_of_date"] == "2026-11-06"
    good = replace(original, valuation=replace(original.valuation, metrics={**metrics,
        "chart_dates_60":[day.isoformat() for day in SESSIONS]}))
    assert _validated_taiwan_official_technicals(good) is good


def month_payload(code="3264", month="20261101"):
    return {"stat":"ok", "code":code, "date":month, "tables":[{"fields":["日 期","成交張數","成交仟元","收盤","漲跌"],
        "data":[["115/11/05", "10,612", "1,958,437", "179.50", "-17.50"],
                ["115/11/06", "15,239", "2,498,834", "164.50", "-15.00"],
                ["115/11/09", "1", "1", "160", "-4.50"]]}]}


def test_tpex_official_month_parser_verifies_identity_units_and_future_cutoff():
    ticker=TickerConfig("3264.TWO", "欣銓", market="tpex")
    rows=_tpex_stock_month_history(month_payload(), ticker, NOW, date(2026,11,6), date(2026,11,1))
    assert [row.close for row in rows] == [179.5,164.5]
    assert rows[-1].trading_shares == 15_239_000
    assert rows[-1].turnover_twd == 2_498_834_000
    assert _tpex_stock_month_history(month_payload(code="5425"), ticker, NOW, date(2026,11,6), date(2026,11,1)) == []
    assert _tpex_stock_month_history(month_payload(month="20261001"), ticker, NOW, date(2026,11,6), date(2026,11,1)) == []


def test_tpex_history_is_bounded_and_queries_explicit_months(monkeypatch):
    provider=TaiwanMarketDataProvider(include_market_overview=False, include_quote_history=True)
    ticker=TickerConfig("3264.TWO", "欣銓", market="tpex")
    seen=[]
    def get_json(url,params=None):
        seen.append((url,params))
        return month_payload() if params["date"] == "2026/11/01" else {"stat":"ok","code":"3264","date":params["date"].replace("/",""),"tables":[]}
    monkeypatch.setattr(provider,"_get_json",get_json)
    rows=provider._tpex_watchlist_history([ticker], date(2026,11,6),NOW,[])
    assert len(rows)==2
    assert [p["date"] for _,p in seen]==["2026/11/01","2026/10/01","2026/09/01"]
    assert all(url==TPEX_STOCK_HISTORY_URL for url,_ in seen)
