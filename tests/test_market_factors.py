from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stock_daily_research import market_factors as factors
from stock_daily_research.models import TaiwanMarketSnapshot, TickerConfig, TickerReport
from stock_daily_research.report import stock_health_diagnostic
from stock_daily_research.storage import init_db


UTC = timezone.utc
CUTOFF = datetime(2026, 12, 10, 23, tzinfo=UTC)


def item(symbol, market, **kwargs):
    ticker = TickerConfig(symbol=symbol, company_name=symbol, market=market, **kwargs)
    return TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=None, earnings=None)


def test_official_taiwan_revenue_uses_published_period_and_capabilities(tmp_path):
    conn = init_db(tmp_path / "factors.db")
    snapshot = TaiwanMarketSnapshot(ticker="2330.TW", revenue_month="115/11", monthly_revenue_yoy_pct=30,
                                    monthly_revenue_mom_pct=-15, retrieved_at=CUTOFF)
    stock = replace(item("2330.TW", "twse"), taiwan_market=snapshot)
    otc = replace(item("6789.TWO", "tpex"), taiwan_market=replace(snapshot, monthly_revenue_mom_pct=None))
    etf = replace(item("0050.TW", "twse", has_fundamentals=False), taiwan_market=snapshot)
    result = factors.attach_market_factors(conn, [stock, otc, etf], CUTOFF, online=False)
    assert result[0].market_factors["revenue_yoy"]["as_of"][:10] == "2026-11-01"
    for row, expected, source in zip(result[:2], (65, 95), ("TWSE", "TPEX")):
        dim = next(d for d in stock_health_diagnostic(row, CUTOFF.date())["dimensions"] if d["key"] == "fundamental")
        assert dim["score"] == expected and source in " ".join(dim["evidence"])
    assert not result[2].market_factors
    older, = factors.attach_market_factors(conn, [stock], CUTOFF - timedelta(hours=1), online=False)
    assert not older.market_factors
    replay, = factors.attach_market_factors(conn, [replace(stock, taiwan_market=None)], CUTOFF, online=False)
    assert replay.market_factors == result[0].market_factors
    stale_dim = next(d for d in stock_health_diagnostic(replay, date(2027,2,1))["dimensions"] if d["key"] == "fundamental")
    assert not stale_dim["available"]


def test_farside_treats_zero_incomplete_and_future_rows_distinctly(monkeypatch):
    table = """<table><tr><th>Date</th><th>A</th><th>B</th><th>Total</th></tr>
        <tr><td>09 Dec 2026</td><td>1</td><td>(1)</td><td>0.0</td></tr>
        <tr><td>10 Dec 2026</td><td>(12.3)</td><td>-</td><td>(12.3)</td></tr>
        <tr><td>11 Dec 2026</td><td>90</td><td>10</td><td>100</td></tr></table>"""
    monkeypatch.setattr(factors, "_request", lambda url: SimpleNamespace(text=table))
    partial = factors.fetch_flow("BTC", CUTOFF)
    assert (partial["value"], partial["provisional"], partial["as_of"][:10]) == (-12.3, True, "2026-12-10")
    before_close = factors.fetch_flow("ETH", CUTOFF - timedelta(hours=5))
    assert before_close["value"] == 0 and not before_close["provisional"]


def test_settled_funding_and_dominance_remain_asset_specific(monkeypatch):
    def getter(url, params=None):
        if url == factors.FUNDING:
            symbol = params["instId"]
            data = [{"instId":symbol, "fundingTime":int(t.timestamp()*1000), "realizedRate":rate, "fundingRate":0.5}
                    for t,rate in ((CUTOFF + timedelta(minutes=1), 0.1), (CUTOFF, -0.0001))]
            return SimpleNamespace(json=lambda: {"code":"0", "data":data})
        return SimpleNamespace(json=lambda: {"data":{"updated_at":int(CUTOFF.timestamp()), "market_cap_percentage":{"btc":57.1,"eth":10.5}}})
    monkeypatch.setattr(factors, "_request", getter)
    assert factors.fetch_funding("ETH", CUTOFF)["value"] == pytest.approx(-.01)
    assert {s:o["value"] for s,o in factors.fetch_dominance(CUTOFF).items()} == {"BTC":57.1, "ETH":10.5}
    with pytest.raises(ValueError):
        factors.fetch_dominance(CUTOFF - timedelta(seconds=1))


def test_crypto_replay_preserves_stale_observation_and_omits_other_market(tmp_path):
    conn = init_db(tmp_path / "replay.db")
    old = CUTOFF - timedelta(days=2)
    obs = factors._observation(0, old, "OKX", factors.FUNDING, "%")
    factors._store(conn, "BTC-USD", "funding", obs, old)
    factors._store(conn, "BTC-USD", "funding", {**obs, "value":9}, CUTOFF + timedelta(days=1))
    btc, eth, us = factors.attach_market_factors(conn, [item("BTC-USD","crypto"), item("ETH-USD","crypto"),
                                                       item("AAOI","us")], CUTOFF, online=False)
    assert btc.market_factors["funding"]["value"] == 0
    assert btc.market_factors["funding"]["status"] == "沿用舊值"
    assert not eth.market_factors and not us.market_factors
