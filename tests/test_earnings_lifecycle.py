"""Business-level regressions: observations must survive reruns and time travel."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from stock_daily_research.models import EarningsDate, TickerConfig, TickerReport
from stock_daily_research.runner import _apply_earnings_fallbacks
from stock_daily_research.storage import init_db, load_latest_earnings_schedule, save_earnings


def observation(when="2026-11-02", known="2026-10-28T00:00:00+00:00", ticker="AAPL"):
    return EarningsDate(ticker, ticker, date.fromisoformat(when), "after_market", None, None,
                        None, None, "Nasdaq/Zacks 公開財報日曆（已排程）", datetime.fromisoformat(known))


def test_refreshing_same_event_preserves_what_a_previous_report_knew(tmp_path):
    first = observation()
    refreshed = replace(first, source_retrieved_at=datetime(2026, 10, 30, tzinfo=timezone.utc))
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_earnings(conn, first)
        save_earnings(conn, refreshed)
        historical = load_latest_earnings_schedule(conn, "AAPL", known_on_or_before=date(2026, 10, 28))
    assert historical == first, "a later refresh must not erase earlier knowledge"


def test_taipei_day_cutoff_excludes_next_local_days_observation(tmp_path):
    # 10/29 17:00 UTC is already 10/30 01:00 in Taipei.
    learned_tomorrow = observation(known="2026-10-29T17:00:00+00:00")
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_earnings(conn, learned_tomorrow)
        assert load_latest_earnings_schedule(conn, "AAPL", known_on_or_before=date(2026, 10, 29)) is None


def test_one_tickers_calendar_cannot_be_used_for_another_ticker(tmp_path):
    item = TickerReport(TickerConfig("META", "Meta"), [], [], None, observation())
    with init_db(tmp_path / "db.sqlite3") as conn:
        checked = _apply_earnings_fallbacks(conn, [item], date(2026, 10, 29))[0]
    assert checked.earnings is None, "AAPL's valid date must never become META's event"
    assert any("代碼不符" in warning for warning in checked.warnings)


@pytest.mark.parametrize("scheduled,age,usable", [
    (False, 13, True), (False, 14, True), (False, 15, False),
    (True, 44, True), (True, 45, True), (True, 46, False),
])
def test_cache_expiry_boundaries_are_checked_through_sqlite_and_runner(tmp_path, scheduled, age, usable):
    anchor = date(2026, 10, 30)
    known = datetime.combine(anchor - timedelta(days=age), datetime.min.time(), timezone.utc)
    event = replace(observation(), source_retrieved_at=known,
                    source="Nasdaq/Zacks 公開財報日曆（已排程）" if scheduled else "yfinance")
    item = TickerReport(TickerConfig("AAPL", "Apple"), [], [], None, None)
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_earnings(conn, event)
        checked = _apply_earnings_fallbacks(conn, [item], anchor)[0]
    assert (checked.earnings is not None) is usable


def test_refresh_history_migration_is_additive_and_idempotent(tmp_path):
    path = tmp_path / "db.sqlite3"
    first = observation()
    with init_db(path) as conn:
        save_earnings(conn, first)
        conn.commit()
        # Simulate a pre-history database without modifying user databases.
        conn.execute("DROP TABLE earnings_observations")
        conn.commit()
    for _ in range(2):
        with init_db(path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM earnings_observations").fetchone()[0] == 1
            assert load_latest_earnings_schedule(conn, "AAPL", known_on_or_before=date(2026, 10, 28)) == first


@pytest.mark.parametrize("when,market,session,expected", [
    ("2026-12-31", "us", "after_market", "2027-01-01"),
    ("2026-03-06", "us", "after_market", "2026-03-07"),
    ("2026-03-09", "us", "after_market", "2026-03-10"),
    ("2026-11-02", "us", "after_market", "2026-11-03"),
    ("2026-10-30", "us", "before_market", "2026-10-30"),
    ("2026-10-30", "twse", "after_market", "2026-10-30"),
    ("2026-10-30", "tpex", "before_market", "2026-10-30"),
    ("2028-02-29", "us", "after_market", "2028-03-01"),
])
def test_report_calendar_boundaries(when, market, session, expected):
    from stock_daily_research.earnings import report_earnings_date
    item = TickerReport(TickerConfig("TEST", "Test", market=market), [], [], None,
                        replace(observation(when), time_of_day=session))
    assert report_earnings_date(item).isoformat() == expected


@pytest.mark.parametrize("known,expected", [
    ("2026-10-29T15:59:59+00:00", True),
    ("2026-10-29T16:00:00+00:00", False),
    ("2026-10-30T00:00:00+08:00", False),
])
def test_local_midnight_boundary(tmp_path, known, expected):
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_earnings(conn, observation(known=known))
        event = load_latest_earnings_schedule(conn, "AAPL", known_on_or_before=date(2026, 10, 29))
        assert (event is not None) is expected


@pytest.mark.parametrize("failure", ["no-date", "timeout", "bad-response"], ids=["coverage-gap", "transient-outage", "malformed-data"])
def test_provider_parser_cache_and_rerun_survive_source_failures(tmp_path, monkeypatch, failure):
    import requests
    import stock_daily_research.valuation as valuation
    from stock_daily_research.runner import _fetch_one_ticker
    payload = {"data": {
        "heading": "AAPL Earnings Date",
        "announcement": "Earnings announcement* for AAPL: Nov 02, 2026",
        "reportText": "Apple is expected to report earnings on 11/02/2026 after market close.",
    }}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 28, tzinfo=timezone.utc)

    monkeypatch.setattr(valuation, "datetime", Clock)
    monkeypatch.setattr(valuation, "_nasdaq_get_json", lambda *a, **kw: payload)
    ticker = TickerConfig("AAPL", "Apple")
    options = dict(news_provider=None, signals=[], fetch_news=False, fetch_valuation=False,
                   fetch_nasdaq_earnings_calendar=True, lookback_days=3, max_articles=5)
    live = _fetch_one_ticker(ticker, price_fallback_as_of=date(2026, 10, 28), **options)
    assert live.earnings.earnings_date == date(2026, 11, 2)
    retrieved = live.earnings.source_retrieved_at
    with init_db(tmp_path / "db.sqlite3") as conn:
        _apply_earnings_fallbacks(conn, [live], date(2026, 10, 28))
        if failure == "no-date":
            monkeypatch.setattr(valuation, "_nasdaq_get_json", lambda *a, **kw: {"data": {"announcement": "", "reportText": "No upcoming date"}})
        elif failure == "bad-response":
            monkeypatch.setattr(valuation, "_nasdaq_get_json", lambda *a, **kw: {"data": []})
        else:
            def timeout(*args, **kwargs):
                raise requests.Timeout("controlled timeout")
            monkeypatch.setattr(valuation, "_nasdaq_get_json", timeout)
        unavailable = _fetch_one_ticker(ticker, price_fallback_as_of=date(2026, 10, 30), **options)
        recovered = _apply_earnings_fallbacks(conn, [unavailable], date(2026, 10, 30))[0]
        assert recovered.earnings.earnings_date == date(2026, 11, 2)
        assert recovered.earnings.source_retrieved_at == retrieved
        expired = _apply_earnings_fallbacks(conn, [unavailable], date(2026, 11, 3))[0]
        assert expired.earnings is None
        assert expired.last_earnings.earnings_date == date(2026, 11, 2)


@pytest.mark.parametrize("field,value", [
    ("heading", "META Earnings Date"),
    ("announcement", "Earnings announcement* for META: Nov 02, 2026"),
])
def test_provider_rejects_another_tickers_response(monkeypatch, field, value):
    import stock_daily_research.valuation as valuation
    data = {"heading": "AAPL Earnings Date", "announcement": "Earnings announcement* for AAPL: Nov 02, 2026",
            "reportText": "Apple is expected to report earnings on 11/02/2026 after market close."}
    data[field] = value
    monkeypatch.setattr(valuation, "_nasdaq_get_json", lambda *a, **kw: {"data": data})
    with pytest.raises(ValueError, match="ticker"):
        valuation.fetch_nasdaq_earnings_date(TickerConfig("AAPL", "Apple"))
