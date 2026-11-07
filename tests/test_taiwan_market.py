from datetime import date, datetime, timezone
import subprocess

import pytest
import requests
from stock_daily_research.models import TickerConfig
from stock_daily_research import taiwan_market
from stock_daily_research.taiwan_market import (
    TPEX_DIVIDEND_URL,
    TPEX_INSTITUTIONAL_SUMMARY_URL,
    TPEX_INSTITUTIONAL_URL,
    TPEX_MONTHLY_REVENUE_URL,
    TPEX_COMPANY_PROFILE_URL,
    TPEX_VALUATION_URL,
    TWSE_DAILY_CLOSE_URL,
    TWSE_DIVIDEND_URL,
    TWSE_INSTITUTIONAL_URL,
    TWSE_INSTITUTIONAL_SUMMARY_URL,
    TWSE_MARGIN_URL,
    TWSE_MONTHLY_REVENUE_URL,
    TWSE_COMPANY_PROFILE_URL,
    TWSE_VALUATION_URL,
    TaiwanMarketDataProvider,
    _margin_maintenance_snapshot,
    _company_profile_rows,
    _tpex_market_highlight_snapshot,
    _tpex_market_sessions,
    _twse_market_session,
    _tpex_institutional_market_snapshot,
    _twse_institutional_market_snapshot,
)


def _u(*points: str) -> str:
    return "".join(chr(int(point, 16)) for point in points)


def test_historical_provider_skips_current_only_disclosures(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(
        include_current_disclosures=False,
        include_market_overview=False,
        include_institutional_market=False,
        include_market_pulse=False,
    )
    ticker = TickerConfig(
        symbol="2330.TW",
        company_name="台積電",
        market="twse",
        currency="TWD",
    )
    for method_name in (
        "_monthly_revenue",
        "_cash_dividends",
        "_official_valuation_snapshots",
    ):
        monkeypatch.setattr(
            provider,
            method_name,
            lambda *_args, _method=method_name, **_kwargs: (_ for _ in ()).throw(
                AssertionError(f"historical report must not call {_method}")
            ),
        )
    monkeypatch.setattr(provider, "_institutional_flow", lambda *_args, **_kwargs: {})

    result = provider.fetch([ticker], date(2026, 4, 28))

    assert result.valuations == {}
    assert result.snapshots == {}


def test_provider_normalizes_official_taiwan_disclosures(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)
    code = _u("516c", "53f8", "4ee3", "865f")
    revenue_month = _u("8cc7", "6599", "5e74", "6708")
    revenue = _u("7576", "6708", "71df", "6536")
    mom = _u("4e0a", "6708", "6bd4", "8f03", "589e", "6e1b", "0028", "0025", "0029")
    yoy = _u("53bb", "5e74", "540c", "6708", "589e", "6e1b", "0028", "0025", "0029")
    dividend_year = _u("80a1", "5229", "6240", "5c6c", "5e74", "5ea6")
    cash_dividend = _u("80a1", "6771", "914d", "767c", "002d", "76c8", "9918", "5206", "914d", "4e4b", "73fe", "91d1", "80a1", "5229", "0028", "5143", "002f", "80a1", "0029")
    ticker_code = _u("8b49", "5238", "4ee3", "865f")
    foreign = _u("5916", "9678", "8cc7", "8cb7", "8ce3", "8d85", "80a1", "6578", "0028", "4e0d", "542b", "5916", "8cc7", "81ea", "71df", "5546", "0029")
    trust = _u("6295", "4fe1", "8cb7", "8ce3", "8d85", "80a1", "6578")
    dealer = _u("81ea", "71df", "5546", "8cb7", "8ce3", "8d85", "80a1", "6578")

    def fake_get_json(url: str, params=None):
        if url == TWSE_MONTHLY_REVENUE_URL:
            return [{code: "2330", revenue_month: "202606", revenue: "100,000", mom: "2.5", yoy: "18.7"}]
        if url == TWSE_DIVIDEND_URL:
            return [{code: "2330", dividend_year: "2025", cash_dividend: "5.0"}]
        if url in {TWSE_VALUATION_URL, TWSE_COMPANY_PROFILE_URL}:
            return []
        assert url == TWSE_INSTITUTIONAL_URL
        return {"fields": [ticker_code, foreign, trust, dealer], "data": [["2330", "12,345", "-234", "50"]]}

    monkeypatch.setattr(provider, "_get_json", fake_get_json)
    result = provider.fetch(
        [TickerConfig(symbol="2330.TW", company_name="TSMC", market="twse", currency="TWD")],
        date(2026, 7, 14),
    )

    snapshot = result.snapshots["2330.TW"]
    assert snapshot.revenue_month == "202606"
    assert snapshot.monthly_revenue == 100000.0
    assert snapshot.monthly_revenue_mom_pct == 2.5
    assert snapshot.monthly_revenue_yoy_pct == 18.7
    assert snapshot.cash_dividend_per_share == 5.0
    assert snapshot.dividend_year == "2025"
    assert snapshot.foreign_net_shares == 12345.0
    assert snapshot.investment_trust_net_shares == -234.0
    assert snapshot.dealer_net_shares == 50.0
    assert snapshot.institutional_as_of == date(2026, 7, 14)
    assert snapshot.foreign_net_shares_5d == 61725.0
    assert snapshot.investment_trust_net_shares_5d == -1170.0
    assert snapshot.institutional_net_shares == 12161.0
    assert snapshot.institutional_net_shares_5d == 60805.0
    assert snapshot.institutional_net_buy_days_5d == 5
    assert snapshot.institutional_flow_days == 5
    assert result.warnings == []


def test_official_taiwan_valuation_preserves_ttm_basis_and_share_count(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)

    def fake_get_json(url: str, params=None):
        if url == TWSE_VALUATION_URL:
            return [{
                "Date": "1150924",
                "Code": "2330",
                "PEratio": "21.50",
                "DividendYield": "1.80",
                "PBratio": "7.25",
            }]
        if url == TWSE_COMPANY_PROFILE_URL:
            return [{
                "公司代號": "2330",
                "公司簡稱": "台積電",
                "產業別": "24",
                "已發行普通股數或TDR原股發行股數": "25932370067",
            }]
        raise AssertionError(url)

    monkeypatch.setattr(provider, "_get_json", fake_get_json)
    snapshots = provider._official_valuation_snapshots(
        [TickerConfig(symbol="2330.TW", company_name="台積電", market="twse")],
        datetime(2026, 9, 26, tzinfo=timezone.utc),
        [],
    )

    snapshot = snapshots["2330.TW"]
    assert snapshot.as_of_date == date(2026, 9, 24)
    assert snapshot.metrics["trailing_pe"] == 21.5
    assert snapshot.metrics["price_to_book"] == 7.25
    assert snapshot.metrics["reported_issued_shares"] == 25_932_370_067
    assert "forward_pe" not in snapshot.metrics


def test_provider_skips_non_taiwan_tickers_without_network(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)
    monkeypatch.setattr(provider, "_get_json", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected fetch")))

    result = provider.fetch(
        [TickerConfig(symbol="BTC-USD", company_name="Bitcoin", market="crypto", currency="USD")],
        date(2026, 7, 14),
    )

    assert result.snapshots == {}
    assert result.warnings == []


def test_tpex_ssl_error_uses_macos_curl_with_certificate_verification(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)
    calls: list[list[str]] = []

    def fake_get(*args, **kwargs):
        raise requests.exceptions.SSLError("Subject Key Identifier rejected")

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, b'[{"SecuritiesCompanyCode": "5425"}]', b"")

    monkeypatch.setattr(taiwan_market.requests, "get", fake_get)
    monkeypatch.setattr(taiwan_market.subprocess, "run", fake_run)
    monkeypatch.setattr(taiwan_market.sys, "platform", "darwin")

    payload = provider._get_json(TPEX_MONTHLY_REVENUE_URL, params={"date": "20260820"})

    assert payload == [{"SecuritiesCompanyCode": "5425"}]
    assert calls == [
        [
            "/usr/bin/curl", "--fail", "--silent", "--show-error", "--location",
            "--proto", "=https", "--tlsv1.2", "--connect-timeout", "12",
            "--max-time", "12", f"{TPEX_MONTHLY_REVENUE_URL}?date=20260820",
        ]
    ]
    assert "--insecure" not in calls[0]
    assert "-k" not in calls[0]


def test_ssl_error_for_non_tpex_source_does_not_use_curl(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)

    monkeypatch.setattr(
        taiwan_market.requests,
        "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(requests.exceptions.SSLError("bad cert")),
    )
    monkeypatch.setattr(
        taiwan_market.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("curl must not run")),
    )

    with pytest.raises(requests.exceptions.SSLError, match="bad cert"):
        provider._get_json(TWSE_MONTHLY_REVENUE_URL)


def test_tpex_tls_fallback_rejects_invalid_utf8_payload(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)

    monkeypatch.setattr(
        taiwan_market.requests,
        "get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(requests.exceptions.SSLError("bad cert")),
    )
    monkeypatch.setattr(
        taiwan_market.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, b"\xff", b""),
    )
    monkeypatch.setattr(taiwan_market.sys, "platform", "darwin")

    with pytest.raises(requests.exceptions.RequestException, match="invalid response"):
        provider._get_json(TPEX_MONTHLY_REVENUE_URL)


def test_provider_stops_retrying_a_host_after_dns_failure(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)
    calls = 0

    def fake_get(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise requests.exceptions.ConnectionError("Failed to resolve official host")

    monkeypatch.setattr(taiwan_market.requests, "get", fake_get)

    with pytest.raises(requests.exceptions.ConnectionError):
        provider._get_json(TWSE_MONTHLY_REVENUE_URL)
    with pytest.raises(requests.exceptions.ConnectionError):
        provider._get_json(TWSE_DIVIDEND_URL)

    assert calls == 1

    warnings: list[str] = []
    assert provider._monthly_revenue(TWSE_MONTHLY_REVENUE_URL, "TWSE", warnings) == {}
    assert warnings == ["TWSE monthly revenue temporarily unavailable."]

def test_provider_normalizes_tpex_disclosures(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)
    code = _u("516c", "53f8", "4ee3", "865f")
    revenue_month = _u("8cc7", "6599", "5e74", "6708")
    revenue = _u("71df", "696d", "6536", "5165", "002d", "7576", "6708", "71df", "6536")
    yoy = _u("71df", "696d", "6536", "5165", "002d", "53bb", "5e74", "540c", "6708", "589e", "6e1b", "0028", "0025", "0029")
    dividend_year = _u("80a1", "5229", "5e74", "5ea6")
    cash_dividend = _u("80a1", "6771", "914d", "767c", "5167", "5bb9", "002d", "76c8", "9918", "5206", "914d", "4e4b", "73fe", "91d1", "80a1", "5229", "0028", "5143", "002f", "80a1", "0029")

    def fake_get_json(url: str, params=None):
        if url == TPEX_MONTHLY_REVENUE_URL:
            return [{code: "5425", revenue_month: "11506", revenue: "2,000,000", yoy: "12.5"}]
        if url == TPEX_DIVIDEND_URL:
            return [{code: "5425", dividend_year: "114", cash_dividend: "3.2"}]
        if url in {TPEX_VALUATION_URL, TPEX_COMPANY_PROFILE_URL}:
            return []
        assert url == TPEX_INSTITUTIONAL_URL
        return [{
            "Date": "1150714", "SecuritiesCompanyCode": "5425",
            "Foreign Investors include Mainland Area Investors (Foreign Dealers excluded)-Difference": "12,000",
            "SecuritiesInvestmentTrustCompanies-Difference": "-400",
            "Dealers-Difference": "80",
        }]

    monkeypatch.setattr(provider, "_get_json", fake_get_json)
    result = provider.fetch(
        [TickerConfig(symbol="5425.TWO", company_name="Example", market="tpex", currency="TWD")],
        date(2026, 7, 14),
    )

    snapshot = result.snapshots["5425.TWO"]
    assert snapshot.monthly_revenue == 2_000_000.0
    assert snapshot.monthly_revenue_yoy_pct == 12.5
    assert snapshot.cash_dividend_per_share == 3.2
    assert snapshot.foreign_net_shares == 12_000.0
    assert snapshot.investment_trust_net_shares == -400.0
    assert snapshot.dealer_net_shares == 80.0
    assert snapshot.institutional_net_shares == 11_680.0
    assert snapshot.institutional_as_of == date(2026, 7, 14)
    assert snapshot.source == "TPEx OpenAPI"

def test_provider_hides_stale_dividend_disclosures(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider(include_market_overview=False)
    code = _u("516c", "53f8", "4ee3", "865f")
    dividend_year = _u("80a1", "5229", "5e74", "5ea6")
    cash_dividend = _u("80a1", "6771", "914d", "767c", "5167", "5bb9", "002d", "76c8", "9918", "5206", "914d", "4e4b", "73fe", "91d1", "80a1", "5229", "0028", "5143", "002f", "80a1", "0029")

    def fake_get_json(url: str, params=None):
        if url == TPEX_MONTHLY_REVENUE_URL:
            return []
        if url == TPEX_DIVIDEND_URL:
            return [{code: "5425", dividend_year: "109", cash_dividend: "3.2"}]
        if url in {TPEX_VALUATION_URL, TPEX_COMPANY_PROFILE_URL}:
            return []
        assert url == TPEX_INSTITUTIONAL_URL
        return []

    monkeypatch.setattr(provider, "_get_json", fake_get_json)
    result = provider.fetch(
        [TickerConfig(symbol="5425.TWO", company_name="Example", market="tpex", currency="TWD")],
        date(2026, 7, 14),
    )

    assert result.snapshots == {}


def test_twse_institutional_market_summary_uses_named_fields() -> None:
    retrieved_at = datetime(2026, 8, 6, tzinfo=timezone.utc)
    payload = {
        "stat": "OK",
        "date": "20260805",
        "fields": [
            "\u55ae\u4f4d\u540d\u7a31",
            "\u8cb7\u9032\u91d1\u984d",
            "\u8ce3\u51fa\u91d1\u984d",
            "\u8cb7\u8ce3\u5dee\u984d",
        ],
        "data": [
            ["\u81ea\u71df\u5546(\u81ea\u884c\u8cb7\u8ce3)", "0", "0", "-200"],
            ["\u81ea\u71df\u5546(\u907f\u96aa)", "0", "0", "500"],
            ["\u6295\u4fe1", "0", "0", "1,200"],
            ["\u5916\u8cc7\u53ca\u9678\u8cc7(\u4e0d\u542b\u5916\u8cc7\u81ea\u71df\u5546)", "0", "0", "3,000"],
            ["\u5408\u8a08", "0", "0", "4,500"],
        ],
    }

    snapshot = _twse_institutional_market_snapshot(payload, retrieved_at)

    assert snapshot is not None
    assert snapshot.as_of_date == date(2026, 8, 5)
    assert snapshot.market == "twse"
    assert snapshot.foreign_net_twd == 3_000.0
    assert snapshot.investment_trust_net_twd == 1_200.0
    assert snapshot.dealer_net_twd == 300.0
    assert snapshot.total_net_twd == 4_500.0


def test_tpex_institutional_market_summary_normalizes_roc_date() -> None:
    retrieved_at = datetime(2026, 8, 6, tzinfo=timezone.utc)
    payload = [
        {
            "Date": "1150805",
            "Investor": "\u3000\u5916\u8cc7\u53ca\u9678\u8cc7(\u4e0d\u542b\u81ea\u71df\u5546)",
            "Net": "-3,000",
        },
        {
            "Date": "1150805",
            "Investor": "\u6295\u4fe1",
            "Net": "1,000",
        },
        {
            "Date": "1150805",
            "Investor": "\u81ea\u71df\u5546\u5408\u8a08",
            "Net": "-500",
        },
        {
            "Date": "1150805",
            "Investor": "\u4e09\u5927\u6cd5\u4eba\u5408\u8a08*",
            "Net": "-2,500",
        },
    ]

    snapshot = _tpex_institutional_market_snapshot(payload, retrieved_at)

    assert snapshot is not None
    assert snapshot.as_of_date == date(2026, 8, 5)
    assert snapshot.market == "tpex"
    assert snapshot.foreign_net_twd == -3_000.0
    assert snapshot.investment_trust_net_twd == 1_000.0
    assert snapshot.dealer_net_twd == -500.0
    assert snapshot.total_net_twd == -2_500.0


def _margin_payload(on: str = "20260728") -> dict[str, object]:
    return {
        "stat": "OK",
        "date": on,
        "tables": [
            {
                "fields": ["\u9805\u76ee", "\u524d\u65e5\u9918\u984d", "\u4eca\u65e5\u9918\u984d"],
                "data": [
                    ["\u878d\u8cc7(\u4ea4\u6613\u55ae\u4f4d)", "32", "31"],
                    ["\u878d\u8cc7\u91d1\u984d(\u4edf\u5143)", "1,100", "1,000"],
                ],
            },
            {
                "fields": ["\u4ee3\u865f", "\u524d\u65e5\u9918\u984d", "\u4eca\u65e5\u9918\u984d"],
                "data": [
                    ["A", "12", "10"],
                    ["B", "18", "20"],
                    ["C", "2", "1"],
                ],
            },
        ],
    }


def _close_payload(on: str = "20260728") -> dict[str, object]:
    return {
        "stat": "OK",
        "date": on,
        "tables": [
            {
                "fields": ["\u8b49\u5238\u4ee3\u865f", "\u6536\u76e4\u50f9"],
                "data": [["A", "100"], ["B", "50"], ["C", "--"]],
            }
        ],
    }


def test_margin_maintenance_snapshot_uses_same_day_market_value() -> None:
    retrieved_at = datetime(2026, 7, 29, 1, tzinfo=timezone.utc)

    overview = _margin_maintenance_snapshot(
        _margin_payload(),
        _close_payload(),
        retrieved_at,
    )

    assert overview is not None
    assert overview.as_of_date == date(2026, 7, 28)
    assert overview.margin_maintenance_ratio_estimate == 200.0
    assert overview.collateral_value_thousand_twd == 2_000.0
    assert overview.financing_balance_thousand_twd == 1_000.0
    assert overview.previous_financing_balance_thousand_twd == 1_100.0
    assert overview.price_coverage_pct == 96.77
    assert overview.priced_security_count == 2
    assert overview.margin_security_count == 3
    assert overview.source == "TWSE MI_MARGN / MI_INDEX"


def test_margin_maintenance_overview_scans_back_to_latest_trading_day(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider()
    calls: list[tuple[str, str]] = []

    def fake_get_json(url: str, params=None):
        assert params is not None
        requested_date = params["date"]
        calls.append((url, requested_date))
        if url == TWSE_MARGIN_URL:
            if requested_date == "20260729":
                return {"stat": "No data"}
            assert requested_date == "20260728"
            return _margin_payload(requested_date)
        assert url == TWSE_DAILY_CLOSE_URL
        return _close_payload(requested_date)

    monkeypatch.setattr(provider, "_get_json", fake_get_json)
    warnings: list[str] = []

    overview = provider._margin_maintenance_overview(
        date(2026, 7, 29),
        datetime(2026, 7, 29, 1, tzinfo=timezone.utc),
        warnings,
    )

    assert overview is not None
    assert overview.as_of_date == date(2026, 7, 28)
    assert warnings == []
    assert calls == [
        (TWSE_MARGIN_URL, "20260729"),
        (TWSE_MARGIN_URL, "20260728"),
        (TWSE_DAILY_CLOSE_URL, "20260728"),
    ]


def test_institutional_market_overview_rejects_future_disclosures(monkeypatch) -> None:
    provider = TaiwanMarketDataProvider()
    retrieved_at = datetime(2026, 8, 6, tzinfo=timezone.utc)
    twse_payload = {
        "stat": "OK",
        "date": "20260807",
        "fields": ["\u55ae\u4f4d\u540d\u7a31", "\u8cb7\u8ce3\u5dee\u984d"],
        "data": [
            ["\u5916\u8cc7\u53ca\u9678\u8cc7(\u4e0d\u542b\u5916\u8cc7\u81ea\u71df\u5546)", "3,000"],
            ["\u6295\u4fe1", "1,200"],
            ["\u81ea\u71df\u5546(\u81ea\u884c\u8cb7\u8ce3)", "300"],
            ["\u5408\u8a08", "4,500"],
        ],
    }
    tpex_payload = [
        {"Date": "1150807", "Investor": "\u5916\u8cc7\u53ca\u9678\u8cc7(\u4e0d\u542b\u81ea\u71df\u5546)", "Net": "-3,000"},
        {"Date": "1150807", "Investor": "\u6295\u4fe1", "Net": "1,000"},
        {"Date": "1150807", "Investor": "\u81ea\u71df\u5546\u5408\u8a08", "Net": "-500"},
        {"Date": "1150807", "Investor": "\u4e09\u5927\u6cd5\u4eba\u5408\u8a08*", "Net": "-2,500"},
    ]

    def fake_get_json(url: str, params=None):
        if url == TWSE_INSTITUTIONAL_SUMMARY_URL:
            return twse_payload
        assert url == TPEX_INSTITUTIONAL_SUMMARY_URL
        return tpex_payload

    monkeypatch.setattr(provider, "_get_json", fake_get_json)
    warnings: list[str] = []

    snapshots = provider._institutional_market_overview(
        date(2026, 8, 6),
        retrieved_at,
        warnings,
    )

    assert snapshots == []
    assert warnings == [
        "Taiwan institutional market totals unavailable for recent trading days."
    ]

def test_twse_market_session_builds_official_breadth_and_excludes_etfs() -> None:
    retrieved_at = datetime(2026, 8, 6, tzinfo=timezone.utc)
    payload = {
        "stat": "OK",
        "date": "20260805",
        "tables": [
            {
                "fields": [
                    "\u6307\u6578",
                    "\u6536\u76e4\u6307\u6578",
                    "\u6f32\u8dcc\u767e\u5206\u6bd4(%)",
                ],
                "data": [
                    [
                        "\u767c\u884c\u91cf\u52a0\u6b0a\u80a1\u50f9\u6307\u6578",
                        "24,000.00",
                        "1.25",
                    ]
                ],
            },
            {
                "fields": [
                    "\u6210\u4ea4\u7d71\u8a08",
                    "\u6210\u4ea4\u91d1\u984d(\u5143)",
                ],
                "data": [["1.\u4e00\u822c\u80a1\u7968", "500,000,000,000"]],
            },
            {
                "fields": ["\u985e\u578b", "\u6574\u9ad4\u5e02\u5834", "\u80a1\u7968"],
                "data": [
                    ["\u4e0a\u6f32(\u6f32\u505c)", "620(20)", "600(18)"],
                    ["\u4e0b\u8dcc(\u8dcc\u505c)", "300(4)", "280(3)"],
                    ["\u6301\u5e73", "100", "90"],
                ],
            },
            {
                "fields": [
                    "\u8b49\u5238\u4ee3\u865f",
                    "\u8b49\u5238\u540d\u7a31",
                    "\u6210\u4ea4\u80a1\u6578",
                    "\u6210\u4ea4\u91d1\u984d",
                    "\u6536\u76e4\u50f9",
                    "\u6f32\u8dcc(+/-)",
                    "\u6f32\u8dcc\u50f9\u5dee",
                ],
                "data": [
                    ["2330", "\u53f0\u7a4d\u96fb", "10,000", "10,000,000", "1,000", "+", "20"],
                    ["0050", "\u5143\u5927\u53f0\u706350", "5,000", "1,000,000", "200", "-", "2"],
                ],
            },
        ],
    }
    profiles = {
        "2330": {
            "name": "\u53f0\u7a4d\u96fb",
            "industry_code": "24",
            "industry_name": "\u534a\u5c0e\u9ad4",
        }
    }
    flow = {
        "2330": {
            "as_of": date(2026, 8, 5),
            "foreign": 1_000.0,
            "trust": 200.0,
            "dealer": -50.0,
            "total": 1_150.0,
        }
    }

    result = _twse_market_session(payload, profiles, flow, retrieved_at)

    assert result is not None
    pulse, stocks = result
    assert pulse.index_close == 24_000.0
    assert pulse.index_change_pct == 1.25
    assert pulse.turnover_twd == 500_000_000_000.0
    assert (pulse.advancers, pulse.decliners, pulse.unchanged) == (600, 280, 90)
    assert (pulse.limit_up, pulse.limit_down) == (18, 3)
    assert [item.symbol for item in stocks] == ["2330.TW"]
    assert stocks[0].industry_name == "\u534a\u5c0e\u9ad4"
    assert stocks[0].institutional_net_shares == 1_150.0


@pytest.mark.parametrize("with_profiles", [False, True])
def test_twse_watchlist_etf_quotes_do_not_enter_company_breadth(with_profiles) -> None:
    retrieved_at = datetime(2026, 11, 6, tzinfo=timezone.utc)
    payload = {
        "stat": "OK", "date": "20261105", "tables": [{
            "fields": ["證券代號", "證券名稱", "成交股數", "成交金額", "收盤價", "漲跌(+/-)", "漲跌價差"],
            "data": [["2330", "台積電", "1000", "1000000", "1000", "+", "20"],
                     ["0050", "元大台灣50", "2000", "200000", "100", "+", "1"],
                     ["00685L", "群益臺灣加權正2", "3000", "150000", "50", "-", "1"],
                     ["00999A", "未追蹤ETF", "1000", "10000", "10", "+", "1"]],
        }],
    }
    profiles = {"2330": {"name": "台積電", "industry_code": "24", "industry_name": "半導體"}} if with_profiles else {}
    quotes = []
    pulse, stocks = _twse_market_session(payload, profiles, {}, retrieved_at,
        quote_symbols=frozenset({"0050", "00685L"}), quote_history=quotes)
    assert [stock.symbol for stock in stocks] == ["2330.TW"]
    assert (pulse.advancers, pulse.decliners, pulse.unchanged) == (1, 0, 0)
    assert [(quote.symbol, quote.close) for quote in quotes] == [("0050.TW", 100), ("00685L.TW", 50)]
    assert all(quote.as_of_date == date(2026, 11, 5) for quote in quotes)
    assert all(quote.industry_name == "ETF" for quote in quotes)


def test_provider_reuses_official_etf_history_for_prices_and_rsi_without_fundamentals(monkeypatch) -> None:
    from stock_daily_research.models import TickerReport
    from stock_daily_research.runner import _apply_taiwan_official_price_fallbacks
    provider = TaiwanMarketDataProvider(include_market_overview=False,
        include_institutional_market=False, include_market_pulse=True)
    tickers = [TickerConfig(symbol, symbol, market="twse", currency="TWD", has_fundamentals=False)
               for symbol in ("0050.TW", "00685L.TW")]
    requested = []
    def get_json(url, params=None):
        requested.append(url)
        if url == TWSE_COMPANY_PROFILE_URL:
            return [{"公司代號": "2330", "公司簡稱": "台積電", "產業別": "24"}]
        assert url == TWSE_DAILY_CLOSE_URL, "ETFs must not trigger revenue, dividend or fundamental requests"
        when = datetime.strptime(params["date"], "%Y%m%d").date()
        if when > date(2026, 11, 5):
            return {"stat": "沒有符合條件的資料"}
        offset = (date(2026, 11, 5) - when).days
        return {"stat": "OK", "date": params["date"], "tables": [{
            "fields": ["證券代號", "證券名稱", "成交股數", "成交金額", "收盤價", "漲跌(+/-)", "漲跌價差"],
            "data": [["2330", "台積電", "1000", "1000000", "1000", "+", "20"],
                     ["0050", "元大台灣50", "2000", "200000", str(100-offset), "+", "1"],
                     ["00685L", "群益臺灣加權正2", "3000", "150000", str(50-offset), "+", "1"]],
        }]}
    monkeypatch.setattr(provider, "_get_json", get_json)
    monkeypatch.setattr(provider, "_institutional_flow", lambda *a: {})
    result = provider.fetch(tickers, date(2026, 11, 6))
    assert result.valuations == {}
    assert result.snapshots == {}
    assert len(result.quote_history) == 2 * taiwan_market.MARKET_HISTORY_SESSIONS
    assert {stock.symbol for stock in result.market_stocks} == {"2330.TW"}
    assert all(pulse.advancers == 1 for pulse in result.market_pulse)
    rows = _apply_taiwan_official_price_fallbacks(
        [TickerReport(ticker, [], [], None, None) for ticker in tickers],
        [*result.market_stocks, *result.quote_history], date(2026, 11, 6))
    for item, close in zip(rows, (100, 50)):
        assert item.valuation.as_of_date == date(2026, 11, 5)
        assert item.valuation.metrics["last_close"] == close
        assert item.valuation.metrics["rsi_14"] == 100
        assert item.valuation.metrics["forward_eps"] is None
        assert item.valuation.metrics["ttm_eps"] is None
        assert item.earnings is None
        assert not item.ticker.has_fundamentals and not item.ticker.has_earnings


@pytest.mark.parametrize("returned_date,expected_count", [("20261107", 0), ("20261105", 1)])
def test_quote_history_uses_only_accepted_unique_sessions(monkeypatch, returned_date, expected_count) -> None:
    provider = TaiwanMarketDataProvider()
    monkeypatch.setattr(provider, "_company_profiles", lambda *a: {})
    monkeypatch.setattr(provider, "_get_json", lambda *a, **kw: {
        "stat": "OK", "date": returned_date, "tables": [{
            "fields": ["證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差"],
            "data": [["0050", "元大台灣50", "100", "+", "1"]],
        }],
    })
    quotes = []
    pulses, stocks = provider._market_history(date(2026, 11, 6),
        datetime(2026, 11, 6, tzinfo=timezone.utc), [], include_twse=True,
        include_tpex=False, flow_by_symbol={}, quote_symbols=frozenset({"0050"}), quote_history=quotes)
    assert len(quotes) == expected_count
    assert len(pulses) == expected_count
    assert stocks == []


def test_tpex_market_sessions_respect_date_boundary_and_company_classification() -> None:
    retrieved_at = datetime(2026, 8, 6, tzinfo=timezone.utc)
    profiles = _company_profile_rows(
        [{
            "SecuritiesCompanyCode": "5425",
            "CompanyAbbreviation": "\u53f0\u534a",
            "SecuritiesIndustryCode": "24",
        }],
        "tpex",
    )
    payload = [
        {
            "Date": "1150806",
            "SecuritiesCompanyCode": "5425",
            "CompanyName": "\u53f0\u534a",
            "Close": "110",
            "Change": "10",
            "TradingShares": "2,000",
            "TransactionAmount": "220,000",
        },
        {
            "Date": "1150805",
            "SecuritiesCompanyCode": "5425",
            "CompanyName": "\u53f0\u534a",
            "Close": "100",
            "Change": "5",
            "TradingShares": "1,000",
            "TransactionAmount": "100,000",
        },
        {
            "Date": "1150804",
            "SecuritiesCompanyCode": "5425",
            "CompanyName": "\u53f0\u534a",
            "Close": "95",
            "Change": "-1",
            "TradingShares": "900",
            "TransactionAmount": "85,500",
        },
        {
            "Date": "1150805",
            "SecuritiesCompanyCode": "00679B",
            "CompanyName": "ETF",
            "Close": "30",
            "Change": "0.1",
            "TradingShares": "50",
            "TransactionAmount": "1,500",
        },
    ]
    flow = {
        "5425": {
            "as_of": date(2026, 8, 5),
            "foreign": 800.0,
            "trust": 100.0,
            "dealer": -20.0,
            "total": 880.0,
        }
    }

    pulses, stocks = _tpex_market_sessions(
        payload,
        profiles,
        flow,
        retrieved_at,
        date(2026, 8, 5),
        session_limit=6,
    )

    assert {item.as_of_date for item in pulses} == {
        date(2026, 8, 4),
        date(2026, 8, 5),
    }
    assert {item.symbol for item in stocks} == {"5425.TWO"}
    latest = next(item for item in stocks if item.as_of_date == date(2026, 8, 5))
    assert latest.industry_name == "\u534a\u5c0e\u9ad4"
    assert latest.institutional_net_shares == 880.0
    assert all(item.as_of_date <= date(2026, 8, 5) for item in stocks)


def test_tpex_market_highlight_converts_index_points_to_percent() -> None:
    snapshot = _tpex_market_highlight_snapshot(
        [{
            "Date": "1150805",
            "CloseIndex": "250",
            "IndexChange": "5",
            "DailyTradingValue": "225,000",
            "PriceRiseCompanyNumbers": "400",
            "LimitUpCompanyNumbers": "20",
            "PriceDeclineCompanyNumbers": "250",
            "LimitDownCompanyNumbers": "8",
            "PriceFlatCompanyNumbers": "50",
        }],
        datetime(2026, 8, 6, tzinfo=timezone.utc),
        date(2026, 8, 5),
    )

    assert snapshot is not None
    assert snapshot.index_change_pct == 2.0408163265306123
    assert snapshot.turnover_twd == 225_000_000_000.0
    assert snapshot.advancers == 400
    assert snapshot.limit_down == 8
