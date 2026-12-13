from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from stock_daily_research.models import TickerConfig, ValuationSnapshot
import stock_daily_research.runner as runner
import stock_daily_research.valuation as provider


@pytest.fixture(autouse=True)
def controlled_clock_and_network(monkeypatch):
    at = datetime(2026, 11, 6, 1, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)
    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(provider, "datetime", Clock)
    monkeypatch.setattr(provider, "YF_MIN_REQUEST_INTERVAL_SECONDS", 0)
    def blocked(*a, **kw):
        raise AssertionError("test must use controlled HTTP")
    monkeypatch.setattr(provider.requests, "get", blocked)


def snapshot(day="2026-11-04", price=100, source="Nasdaq"):
    return ValuationSnapshot("NVDA", date.fromisoformat(day), source, {
        "last_close": price, "previous_close": price+5,
        "price_history_as_of_date": day, "rsi_14": 40,
        "market_cap": 1e9, "ttm_eps": 5, "forward_eps": 6,
        "analyst_target_mean": 150,
        "forward_pe": round(price / 6, 4),
        "period_schema_version": 1,
        "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM", "forward_pe": "NTM"},
        "reported_eps_period": "2026-09",
        "reported_eps_periods": {"ttm_eps": "2026-09"},
        "reported_eps_observed_on": day,
        "unverified_period_fields": [],
    }, datetime(2026,11,6,1,tzinfo=timezone.utc))


def fetch(ticker=None, **kw):
    return runner._fetch_one_ticker(ticker or TickerConfig("NVDA", "Nvidia"),
        news_provider=None, signals=[], fetch_news=False, fetch_valuation=False,
        fetch_us_chart_price_fallback=True, price_fallback_as_of=kw.pop("as_of", date(2026,11,6)),
        lookback_days=3, max_articles=5, **kw)


def test_stale_nasdaq_close_is_repaired_without_yahoo_metadata(monkeypatch):
    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", lambda *a, **kw: snapshot())
    seen = []
    def chart(ticker, *, as_of):
        seen.append(as_of)
        return replace(snapshot("2026-11-05", 90, runner.YAHOO_CHART_PRICE_SOURCE),
                       metrics={"last_close":90, "price_history_as_of_date":"2026-11-05", "rsi_14":25})
    monkeypatch.setattr(runner, "fetch_yahoo_chart_price_valuation", chart)
    result = fetch(fetch_nasdaq_price_fallback=True)
    assert seen == [date(2026,11,5)]
    assert result.valuation.metrics["last_close"] == 90
    assert result.valuation.metrics["rsi_14"] == 25
    assert result.valuation.metrics["market_cap"] == 1e9
    assert result.valuation.metrics["fundamentals_as_of_dates"]["market_cap"] == "2026-11-04"
    assert result.valuation.metrics["fundamentals_sources"]["market_cap"] == "Nasdaq"
    assert result.valuation.metrics["trailing_pe"] == 18
    assert any("2026-11-05" in w for w in result.warnings)


def test_lagging_yahoo_close_is_repaired_by_nasdaq_without_reusing_old_technicals(monkeypatch):
    old = snapshot(source="yfinance")
    latest = replace(snapshot("2026-11-05", 109.5, runner.NASDAQ_US_PRICE_SOURCE),
                     metrics={"last_close": 109.5, "price_history_as_of_date": "2026-11-05",
                              "rsi_14": 60.0})
    requested = []

    def nasdaq(_, *, as_of):
        requested.append(as_of)
        return latest

    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation", nasdaq)
    monkeypatch.setattr(runner, "fetch_yahoo_chart_price_valuation",
                        lambda *_a, **_kw: pytest.fail("Nasdaq already supplied the target session"))
    result = fetch(cached_valuation=old, fetch_nasdaq_price_fallback=True)
    assert requested == [date(2026, 11, 5)]
    assert result.valuation.source == runner.NASDAQ_US_PRICE_SOURCE
    assert result.valuation.metrics["last_close"] == 109.5
    assert result.valuation.metrics["rsi_14"] == 60
    assert result.valuation.metrics["fundamentals_as_of_dates"]["forward_eps"] == "2026-11-04"
    assert result.valuation.metrics["forward_pe"] == 18.25


def test_chart_price_refresh_preserves_individual_fundamental_origins(monkeypatch):
    # A current company field may be observed on the report date, later than
    # yesterday's price session; those are separate clocks.
    old = replace(snapshot(), as_of_date=date(2026,11,6))
    old = replace(old, metrics={**old.metrics, "fundamentals_as_of_dates":{"forward_eps":"2026-10-29"},
                               "fundamentals_sources":{"forward_eps":"Dated analyst"}})
    monkeypatch.setattr(runner, "fetch_yahoo_chart_price_valuation", lambda *a, **kw:
        replace(snapshot("2026-11-05",90), metrics={"last_close":90}))
    result = fetch(cached_valuation=old).valuation
    assert result.metrics["fundamentals_as_of_dates"]["forward_eps"] == "2026-10-29"
    assert result.metrics["fundamentals_sources"]["forward_eps"] == "Dated analyst"
    assert result.metrics["fundamentals_as_of_dates"]["market_cap"] == "2026-11-06"


@pytest.mark.parametrize("day,as_of", [("2026-11-05","2026-11-06"), ("2026-11-06","2026-11-09")])
def test_current_close_does_not_make_extra_request(monkeypatch, day, as_of):
    # The historical cutoff is bounded by the real completed session.
    at = datetime(2026,11,9,1,tzinfo=timezone.utc) if day.endswith("06") else datetime(2026,11,6,1,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None): return at
    monkeypatch.setattr(runner,"datetime",Clock)
    monkeypatch.setattr(runner,"fetch_yahoo_chart_price_valuation",lambda *a,**kw: pytest.fail("fresh close must use cache"))
    old=snapshot(day)
    assert fetch(cached_valuation=old,as_of=date.fromisoformat(as_of)).valuation == old


@pytest.mark.parametrize("outcome", ["failure", "older", "empty", "future"])
def test_failed_or_worse_chart_keeps_original_price_date(monkeypatch, outcome):
    old=snapshot()
    def chart(*a,**kw):
        if outcome=="failure": raise ValueError("controlled outage")
        if outcome=="empty": return replace(snapshot(),metrics={"last_close":None})
        return snapshot("2026-11-03" if outcome=="older" else "2026-11-06",999)
    monkeypatch.setattr(runner,"fetch_yahoo_chart_price_valuation",chart)
    result=fetch(cached_valuation=old)
    assert result.valuation == old
    assert result.warnings


def test_chart_refresh_respects_historical_cutoff(monkeypatch):
    seen=[]
    def chart(*a,as_of):
        seen.append(as_of)
        return snapshot("2026-11-03",90)
    monkeypatch.setattr(runner,"fetch_yahoo_chart_price_valuation",chart)
    assert fetch(cached_valuation=snapshot("2026-11-02"),as_of=date(2026,11,3)).valuation.as_of_date == date(2026,11,3)
    assert seen==[date(2026,11,3)]


@pytest.mark.parametrize("market,symbol",[("twse","2330.TW"),("crypto","BTC-USD")])
def test_us_repair_does_not_request_other_markets(monkeypatch,market,symbol):
    monkeypatch.setattr(runner,"fetch_yahoo_chart_price_valuation",lambda *a,**kw: pytest.fail("cross-market request"))
    assert fetch(TickerConfig(symbol,symbol,market=market,has_fundamentals=False)).valuation is None


def test_runner_keeps_chart_fallback_enabled_when_metadata_health_fails(tmp_path,monkeypatch):
    monkeypatch.setattr(runner,"_yahoo_finance_available",lambda:False)
    monkeypatch.setattr(runner,"_nasdaq_finance_available",lambda:False)
    monkeypatch.setattr(runner,"_nasdaq_history_available",lambda:False)
    monkeypatch.setattr(runner,"get_or_create_local_api_token",lambda:"test")
    seen=[]
    def chart(*a,**kw):
        seen.append(kw["as_of"])
        return snapshot("2026-11-05",90,runner.YAHOO_CHART_PRICE_SOURCE)
    monkeypatch.setattr(runner,"fetch_yahoo_chart_price_valuation",chart)
    config=tmp_path/"watch.yaml"
    config.write_text("settings:\n  report_timezone: Asia/Taipei\ntickers:\n  - symbol: NVDA\n    company_name: Nvidia\n    has_earnings: false\n")
    options=dict(config_path=config,db_path=tmp_path/"db.sqlite3",output_dir=tmp_path/"reports",
                 fetch_news=False,fetch_macro=False,fetch_taiwan_data=False,fetch_us_margin=False,progress=False)
    result=runner.run_daily(**options)
    assert seen==[date(2026,11,5)]
    assert result.ticker_reports[0].valuation.metrics["last_close"]==90
    # The independent close also survives an offline run without a request.
    offline=runner.run_daily(**options,offline=True)
    assert seen==[date(2026,11,5)]
    assert offline.ticker_reports[0].valuation.metrics["last_close"]==90


def test_nasdaq_summary_outage_keeps_history_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    monkeypatch.setattr(runner, "get_or_create_local_api_token", lambda: "test")

    class HistoryResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"tradesTable": {"rows": [{"date": "11/05/2026"}]}}}

    def history_probe(url, **kwargs):
        assert url.endswith("/AAPL/historical")
        assert kwargs["params"]["limit"] == 1
        return HistoryResponse()

    monkeypatch.setattr(runner.requests, "get", history_probe)
    monkeypatch.setattr(runner, "fetch_nasdaq_us_price_valuation",
                        lambda _, **kw: snapshot("2026-11-05", 109.5, runner.NASDAQ_US_PRICE_SOURCE))
    config = tmp_path / "watch.yaml"
    config.write_text("tickers:\n  - symbol: NVDA\n    company_name: Nvidia\n")
    report = runner.run_daily(config, db_path=tmp_path / "db.sqlite3", output_dir=tmp_path / "reports",
                             fetch_news=False, fetch_macro=False, fetch_taiwan_data=False,
                             fetch_us_margin=False, progress=False)
    assert report.ticker_reports[0].valuation.metrics["last_close"] == 109.5


def chart_payload():
    days=[datetime(2026,11,d,14,30,tzinfo=timezone.utc) for d in (3,4,5,6)]
    return {"chart":{"result":[{"meta":{"regularMarketPrice":999,"fulldayPrice":888},
        "timestamp":[int(d.timestamp()) for d in days],
        "indicators":{"quote":[{"open":[89,99,91,999],"high":[91,101,93,1001],
            "low":[88,98,89,998],"close":[90,100,92,1000],"volume":[100,200,300,400]}],
            "adjclose":[{"adjclose":[45,50,46,500]}]}}]}}


@pytest.mark.parametrize("missing",[False,True])
def test_chart_uses_completed_traded_close_and_never_metadata_quote(monkeypatch,missing):
    payload=chart_payload()
    if missing:
        payload["chart"]["result"][0]["indicators"]["quote"][0]["close"][2]=None
    original=deepcopy(payload)
    class Response:
        def raise_for_status(self): pass
        def json(self): return payload
    monkeypatch.setattr(provider.requests,"get",lambda *a,**kw:Response())
    result=provider.fetch_yahoo_chart_price_valuation(TickerConfig("NVDA","Nvidia"),as_of=date(2026,11,6))
    assert result.as_of_date==date(2026,11,4 if missing else 5)
    assert result.metrics["last_close"]==(100 if missing else 92)
    assert result.metrics["previous_close"]==(90 if missing else 100)
    assert result.metrics["chart_close_60"]==([45,50] if missing else [45,50,46])
    assert result.metrics["price_basis"]=="completed_daily_close"
    assert payload==original
