from datetime import date, datetime, timedelta, timezone

import pytest
import requests

import stock_daily_research.kraken as provider
from stock_daily_research.models import TickerConfig

AT = datetime(2026, 11, 5, 16, tzinfo=timezone.utc)
TICKER = TickerConfig("BTC-USD", "Bitcoin", market="crypto", has_fundamentals=False)


def bar(day, close=100, volume=123):
    stamp = int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp())
    return [stamp, str(close-1), str(close+1), str(close-2), str(close), "999999", str(volume), 10]


def payload(rows=None, pair="XXBTZUSD"):
    return {"error": [], "result": {pair: rows if rows is not None else [
        bar(date(2026, 11, 3), 100), bar(date(2026, 11, 4), 102), bar(date(2026, 11, 5), 9999)], "last": 1}}


@pytest.fixture(autouse=True)
def clock_and_no_delay(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz) if tz else AT.replace(tzinfo=None)
    monkeypatch.setattr(provider, "datetime", Clock)
    monkeypatch.setattr(provider.time, "sleep", lambda *_: None)


class Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status_code = status
        self.closed = False
    def close(self):
        self.closed = True
    def raise_for_status(self):
        if self.status_code >= 400:
            response = requests.Response()
            response.status_code = self.status_code
            raise requests.HTTPError(response=response)
    def json(self):
        return self.data


def test_completed_daily_spot_data_and_public_request_contract(monkeypatch):
    requested = []
    response = Response(payload())
    def get(url, **kwargs):
        requested.append((url, kwargs))
        return response
    monkeypatch.setattr(provider.requests, "get", get)
    value = provider.fetch_kraken_crypto_price_valuation(TICKER)
    assert value.source == provider.KRAKEN_CRYPTO_PRICE_SOURCE
    assert value.as_of_date == date(2026, 11, 4)
    assert value.retrieved_at == AT
    assert value.metrics["last_close"] == 102
    assert value.metrics["previous_close"] == 100
    assert value.metrics["price_history_sessions"] == 2
    assert value.metrics["price_history_as_of_date"] == "2026-11-04"
    assert value.metrics["market_cap"] is None
    assert value.metrics["fifty_two_week_high"] == 103
    assert requested == [(provider.KRAKEN_OHLC_URL, {
        "params": {"pair": "XBTUSD", "interval": 1440},
        "headers": {"User-Agent": "StockDailyResearch/1.0 (personal research)"},
        "timeout": provider.KRAKEN_TIMEOUT,
    })]
    assert response.closed


def test_historical_cutoff_and_unfinished_rows_are_both_excluded(monkeypatch):
    data = payload([bar(date(2026, 11, 3), 100), bar(date(2026, 11, 4), 102),
                    bar(date(2026, 11, 5), 9998), bar(date(2026, 11, 6), 9999)])
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response(data))
    current = provider.fetch_kraken_crypto_price_valuation(TICKER)
    assert current.metrics["last_close"] == 102  # Also reject an unfinished interior row.
    historical = provider.fetch_kraken_crypto_price_valuation(TICKER, as_of=date(2026, 11, 3))
    assert historical.as_of_date == date(2026, 11, 3)
    assert historical.metrics["last_close"] == 100
    assert historical.metrics["previous_close"] is None


def test_volume_uses_seventh_field_and_preserves_zero():
    hist = provider._completed_history(payload([bar(date(2026, 11, 4), volume=0), bar(date(2026, 11, 5))]),
                                       "XXBTZUSD", AT.date(), AT)
    assert hist["Volume"].tolist() == [0.0]


def test_live_endpoint_shape_allows_720_completed_plus_current(monkeypatch):
    first = AT.date()-timedelta(days=720)
    rows = [bar(first+timedelta(days=i), 100+i/10) for i in range(721)]
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response(payload(rows)))
    result = provider.fetch_kraken_crypto_price_valuation(TICKER)
    assert result.as_of_date == AT.date()-timedelta(days=1)
    assert result.metrics["price_history_sessions"] == 720
    assert result.metrics["sma_200"] is not None


def test_eth_maps_to_its_own_spot_pair(monkeypatch):
    def get(url, **kw):
        assert kw["params"]["pair"] == "ETHUSD"
        return Response(payload(pair="XETHZUSD"))
    monkeypatch.setattr(provider.requests, "get", get)
    value = provider.fetch_kraken_crypto_price_valuation(TickerConfig("ETH-USD", "Ether", market="crypto"))
    assert value.ticker == "ETH-USD"


@pytest.mark.parametrize("ticker", [TickerConfig("AAPL", "Apple"),
    TickerConfig("SOL-USD", "Solana", market="crypto"), TickerConfig("BTC-USD", "Bitcoin", market="crypto", currency="TWD")])
def test_unsupported_assets_never_call_the_network(monkeypatch, ticker):
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    with pytest.raises(ValueError):
        provider.fetch_kraken_crypto_price_valuation(ticker)


@pytest.mark.parametrize("data", [None, {}, {"error": ["EGeneral:Invalid arguments"]}, payload(pair="XETHZUSD"),
    payload([]), payload([bar(date(2026, 11, 5))]), payload([bar(date(2026, 11, 5)), bar(date(2026, 11, 6))])])
def test_invalid_error_wrong_pair_or_incomplete_only_is_unavailable(monkeypatch, data):
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response(data))
    with pytest.raises(ValueError):
        provider.fetch_kraken_crypto_price_valuation(TICKER)


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "bad", True])
def test_invalid_prices_cannot_become_a_latest_close(monkeypatch, bad):
    row = bar(date(2026, 11, 4))
    row[4] = bad
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response(payload([
        bar(date(2026, 11, 3), 90), row, bar(date(2026, 11, 5))])))
    assert provider.fetch_kraken_crypto_price_valuation(TICKER).metrics["last_close"] == 90


def test_conflicting_completed_dates_are_rejected(monkeypatch):
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response(payload([
        bar(date(2026, 11, 4), 100), bar(date(2026, 11, 4), 110), bar(date(2026, 11, 5))])))
    with pytest.raises(ValueError, match="conflicting"):
        provider.fetch_kraken_crypto_price_valuation(TICKER)


@pytest.mark.parametrize("status,expected", [(403, 1), (404, 1), (429, 2), (500, 2)])
def test_only_transient_http_failures_are_retried(monkeypatch, status, expected):
    calls = []
    responses = []
    def get(*args, **kwargs):
        calls.append(kwargs)
        response = Response({}, status)
        responses.append(response)
        return response
    monkeypatch.setattr(provider.requests, "get", get)
    with pytest.raises(requests.HTTPError):
        provider.fetch_kraken_crypto_price_valuation(TICKER)
    assert len(calls) == expected
    assert all(response.closed for response in responses)


@pytest.mark.parametrize("error,expected", [(requests.Timeout(), 2), (requests.ConnectionError(), 2),
                                          (requests.exceptions.SSLError(), 1)])
def test_network_retries_do_not_repeat_a_certificate_failure(monkeypatch, error, expected):
    calls = []
    def get(*args, **kwargs):
        calls.append(1)
        raise error
    monkeypatch.setattr(provider.requests, "get", get)
    with pytest.raises(type(error)):
        provider.fetch_kraken_crypto_price_valuation(TICKER)
    assert len(calls) == expected


def test_trailing_52_weeks_do_not_include_two_year_high(monkeypatch):
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response(payload([
        bar(date(2025, 1, 1), 1000), bar(date(2026, 11, 4), 100), bar(date(2026, 11, 5))])))
    value = provider.fetch_kraken_crypto_price_valuation(TICKER)
    assert value.metrics["fifty_two_week_high"] == 101
