from datetime import date, datetime, timezone

import pandas as pd
import pytest

from stock_daily_research.valuation import (
    TECHNICAL_HISTORY_VERSION,
    coerce_date,
    compute_move_quality_metrics,
    compute_right_side_setup_metrics,
    compute_trend_structure_metrics,
    compute_rsi,
    fetch_coinbase_crypto_price_valuation,
    fetch_nasdaq_earnings_date,
    fetch_nasdaq_us_fundamentals,
    fetch_nasdaq_us_price_valuation,
    fetch_technical_indicators,
    fetch_yfinance_analyst_targets,
    fetch_yfinance_eps_metrics,
    fetch_yahoo_chart_price_valuation,
    format_metric_value,
    normalize_yfinance_metrics,
)


def test_fetch_yahoo_chart_price_valuation_keeps_technicals_when_metadata_is_down(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    timestamps = [int(datetime(2026, 8, day, tzinfo=timezone.utc).timestamp()) for day in range(1, 31)]
    closes = [100.0 + day for day in range(30)]
    payload = {
        "chart": {
            "result": [{
                "timestamp": timestamps,
                "indicators": {
                    "quote": [{
                        "open": closes,
                        "high": [value + 1 for value in closes],
                        "low": [value - 1 for value in closes],
                        "close": closes,
                        "volume": [1_000_000 + day for day in range(30)],
                    }],
                    "adjclose": [{"adjclose": closes}],
                },
            }],
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    monkeypatch.setattr(valuation_mod.requests, "get", lambda *_args, **_kwargs: FakeResponse())
    snapshot = fetch_yahoo_chart_price_valuation(
        TickerConfig(symbol="2330.TW", company_name="台積電", market="twse"),
        as_of=date(2026, 8, 30),
    )

    assert snapshot.source == valuation_mod.YAHOO_CHART_PRICE_SOURCE
    assert snapshot.as_of_date == date(2026, 8, 30)
    assert snapshot.metrics["last_close"] == 129.0
    assert snapshot.metrics["previous_close"] == 128.0
    assert snapshot.metrics["rsi_14"] is not None
    assert snapshot.metrics["price_history_sessions"] == 30
    assert snapshot.metrics["market_cap"] is None


def test_fetch_nasdaq_us_price_valuation_normalizes_daily_history(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    rows = [
        {
            "date": "09/23/2026", "close": "$162.20", "volume": "21,238,080",
            "open": "$167.225", "high": "$169.50", "low": "$161.837",
        },
        {
            "date": "09/22/2026", "close": "$167.33", "volume": "23,855,690",
            "open": "$167.545", "high": "$171.19", "low": "$167.25",
        },
    ]
    requested: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {"data": {"tradesTable": {"rows": rows}}}

    def fake_get(url, **kwargs):
        requested["url"] = url
        requested.update(kwargs)
        return FakeResponse()

    monkeypatch.setattr(valuation_mod.requests, "get", fake_get)
    ticker = TickerConfig(symbol="MSTR", company_name="Strategy Inc.", market="us")

    snapshot = fetch_nasdaq_us_price_valuation(ticker, as_of=date(2026, 9, 24))

    assert requested["url"] == valuation_mod.NASDAQ_HISTORY_URL.format(symbol="MSTR")
    assert requested["params"] == {
        "assetclass": "stocks",
        "fromdate": "2024-09-24",
        "todate": "2026-09-24",
        "limit": valuation_mod.NASDAQ_HISTORY_LIMIT,
    }
    assert snapshot.source == "Nasdaq 公開歷史日線（美股價格備援）"
    assert snapshot.as_of_date == date(2026, 9, 23)
    assert snapshot.metrics["last_close"] == 162.20
    assert snapshot.metrics["previous_close"] == 167.33
    assert snapshot.metrics["price_history_as_of_date"] == "2026-09-23"
    assert snapshot.metrics["market_cap"] is None


def test_fetch_nasdaq_us_price_valuation_rejects_non_us_tickers(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    monkeypatch.setattr(
        valuation_mod.requests,
        "get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not fetch")),
    )

    with pytest.raises(ValueError, match="US tickers only"):
        fetch_nasdaq_us_price_valuation(
            TickerConfig(symbol="2330.TW", company_name="台積電", market="twse"),
        )


def test_fetch_nasdaq_us_fundamentals_normalizes_public_summary_and_eps(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    class RecordedObservation(datetime):
        @classmethod
        def now(cls, tz=None):
            observed = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    monkeypatch.setattr(valuation_mod, "datetime", RecordedObservation)
    summary_payload = {
        "data": {
            "summaryData": {
                "MarketCap": {"value": "4,902,476,945,600"},
                "OneYrTarget": {"value": "$335.00"},
                "Sector": {"value": "Technology"},
                "Industry": {"value": "Computer Manufacturing"},
            }
        }
    }
    eps_payload = {
        "data": {
            "earningsPerShare": [
                {"type": "PreviousQuarter", "period": "Dec 2025", "earnings": "2.00", "consensus": "1.80"},
                {"type": "PreviousQuarter", "period": "Mar 2026", "earnings": "2.10", "consensus": "2.00"},
                {"type": "PreviousQuarter", "period": "Jun 2026", "earnings": "2.20", "consensus": "2.10"},
                {"type": "PreviousQuarter", "period": "Sep 2026", "earnings": "2.30", "consensus": "2.20"},
                {"type": "UpcomingQuarter", "period": "Dec 2026", "earnings": None, "consensus": "2.40"},
                {"type": "UpcomingQuarter", "period": "Mar 2027", "earnings": None, "consensus": "2.50"},
                {"type": "UpcomingQuarter", "period": "Jun 2027", "earnings": None, "consensus": "2.60"},
                {"type": "UpcomingQuarter", "period": "Sep 2027", "earnings": None, "consensus": "2.70"},
            ]
        }
    }

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self.payload

    def fake_get(url, **_kwargs):
        if url == valuation_mod.NASDAQ_SUMMARY_URL.format(symbol="AAPL"):
            return FakeResponse(summary_payload)
        if url == valuation_mod.NASDAQ_EPS_URL.format(symbol="AAPL"):
            return FakeResponse(eps_payload)
        raise AssertionError(f"unexpected endpoint: {url}")

    monkeypatch.setattr(valuation_mod.requests, "get", fake_get)
    snapshot = fetch_nasdaq_us_fundamentals(
        TickerConfig(symbol="AAPL", company_name="Apple Inc.", market="us"),
    )

    assert snapshot.source == valuation_mod.NASDAQ_US_FUNDAMENTALS_SOURCE
    assert snapshot.metrics["market_cap"] == 4_902_476_945_600
    assert snapshot.metrics["analyst_target_mean"] == 335.0
    assert snapshot.metrics["sector"] == "Technology"
    assert snapshot.metrics["ttm_eps"] == 8.6
    assert snapshot.metrics["forward_eps"] == 10.2
    assert snapshot.metrics.get("next_fy_eps") is None
    assert snapshot.metrics["metric_periods"]["forward_eps"] == "NTM"
    assert snapshot.metrics["latest_reported_eps"] == 2.3
    assert snapshot.metrics["latest_eps_surprise_pct"] == 4.55


def test_nasdaq_eps_metrics_keeps_zero_and_negative_consensus_forecasts(monkeypatch) -> None:
    from stock_daily_research import valuation as valuation_mod
    from stock_daily_research.valuation import _nasdaq_eps_metrics

    class RecordedObservation(datetime):
        @classmethod
        def now(cls, tz=None):
            observed = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    monkeypatch.setattr(valuation_mod, "datetime", RecordedObservation)
    metrics = _nasdaq_eps_metrics(
        {
            "data": {
                "earningsPerShare": [
                    {"type": "UpcomingQuarter", "period": "Dec 2026", "consensus": "-0.05"},
                    {"type": "UpcomingQuarter", "period": "Mar 2027", "consensus": "0.00"},
                    {"type": "UpcomingQuarter", "period": "Jun 2027", "consensus": "0.03"},
                    {"type": "UpcomingQuarter", "period": "Sep 2027", "consensus": "0.01"},
                ]
            }
        }
    )

    assert metrics["forward_eps"] == -0.01
    assert metrics.get("next_fy_eps") is None


def test_fetch_nasdaq_earnings_date_normalizes_scheduled_event(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    payload = {
        "data": {
            "announcement": "Earnings announcement* for MU: Sep 30, 2026",
            "reportText": (
                "Micron Technology, Inc. Common Stock is expected* to report earnings on "
                "09/30/2026 after market close. The report will be for the fiscal Quarter "
                "ending Aug 2026. According to Zacks Investment Research, based on 10 "
                "analysts' forecasts, the consensus EPS forecast for the quarter is $31.24."
            ),
        }
    }
    monkeypatch.setattr(valuation_mod, "_nasdaq_get_json", lambda *_args, **_kwargs: payload)

    event = fetch_nasdaq_earnings_date(
        TickerConfig(symbol="MU", company_name="Micron Technology, Inc.", market="us")
    )

    assert event.earnings_date == date(2026, 9, 30)
    assert event.time_of_day == "after_market"
    assert event.fiscal_quarter == "Aug"
    assert event.fiscal_year == 2026
    assert event.eps_estimate == 31.24
    assert event.source == valuation_mod.NASDAQ_EARNINGS_SCHEDULED_SOURCE


def test_fetch_nasdaq_earnings_date_marks_algorithm_date_as_estimated(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    payload = {
        "data": {
            "announcement": "Earnings announcement* for AAPL: Oct 29, 2026",
            "reportText": (
                "Apple Inc. Common Stock is estimated to report earnings on 10/29/2026. "
                "The upcoming earnings date is derived from an algorithm based on a "
                "company's historical reporting dates."
            ),
        }
    }
    monkeypatch.setattr(valuation_mod, "_nasdaq_get_json", lambda *_args, **_kwargs: payload)

    event = fetch_nasdaq_earnings_date(
        TickerConfig(symbol="AAPL", company_name="Apple Inc.", market="us")
    )

    assert event.earnings_date == date(2026, 10, 29)
    assert event.source == valuation_mod.NASDAQ_EARNINGS_ESTIMATED_SOURCE


def test_earnings_range_is_not_converted_to_a_confirmed_day() -> None:
    from stock_daily_research.valuation import extract_earnings_date
    assert extract_earnings_date({"Earnings Date": [date(2026, 10, 28), date(2026, 10, 29)]}) is None
    assert extract_earnings_date({"Earnings Date": [date(2026, 10, 28)]}) == date(2026, 10, 28)
    calendar = pd.DataFrame([[date(2026, 10, 28), date(2026, 10, 29)]], index=["Earnings Date"])
    assert extract_earnings_date(calendar) is None


def test_nasdaq_earnings_rejects_conflicting_heading_and_body(monkeypatch) -> None:
    import pytest
    import stock_daily_research.valuation as mod
    from stock_daily_research.models import TickerConfig
    monkeypatch.setattr(mod, "_nasdaq_get_json", lambda *a, **kw: {"data": {
        "announcement": "Earnings announcement* for META: Oct 29, 2026",
        "reportText": "META is expected to report earnings on 10/21/2026 after market close.",
    }})
    with pytest.raises(ValueError, match="disagree"):
        mod.fetch_nasdaq_earnings_date(TickerConfig(symbol="META", company_name="Meta"))


def test_fetch_coinbase_crypto_price_valuation_normalizes_public_ohlcv(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    start = int(datetime(2026, 9, 22, tzinfo=timezone.utc).timestamp())
    payload = [
        [start, 109_000.0, 111_000.0, 110_000.0, 110_500.0, 100.0],
        [start + 86_400, 110_000.0, 112_000.0, 110_500.0, 111_500.0, 110.0],
        [start + 86_400 * 2, 111_000.0, 113_000.0, 111_500.0, 112_500.0, 120.0],
    ]

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    requested: list[tuple[str, dict[str, object]]] = []

    def fake_get(url, **kwargs):
        requested.append((url, kwargs["params"]))
        return FakeResponse()

    monkeypatch.setattr(valuation_mod.requests, "get", fake_get)
    snapshot = fetch_coinbase_crypto_price_valuation(
        TickerConfig(symbol="BTC-USD", company_name="Bitcoin", market="crypto", has_fundamentals=False),
        as_of=date(2026, 9, 24),
    )

    assert len(requested) == 3
    assert all(url == valuation_mod.COINBASE_EXCHANGE_CANDLES_URL.format(product_id="BTC-USD") for url, _ in requested)
    assert all(params["granularity"] == 86400 for _, params in requested)
    assert snapshot.source == valuation_mod.COINBASE_CRYPTO_PRICE_SOURCE
    assert snapshot.as_of_date == date(2026, 9, 24)
    assert snapshot.metrics["last_close"] == 112_500.0
    assert snapshot.metrics["previous_close"] == 111_500.0
    assert snapshot.metrics["market_cap"] is None
    assert snapshot.metrics["atr_20"] is None
    assert snapshot.metrics["volume_vs_20d"] is None


def test_normalize_yfinance_metrics_maps_known_fields() -> None:
    metrics = normalize_yfinance_metrics(
        {
            "marketCap": 1_500_000_000_000,
            "enterpriseValue": 1_450_000_000_000,
            "trailingPE": 44.2,
            "forwardPE": 26.6,
            "trailingEps": 8.1,
            "forwardEps": 9.4,
            "targetLowPrice": 160.0,
            "targetMeanPrice": 215.0,
            "targetMedianPrice": 220.0,
            "targetHighPrice": 280.0,
            "numberOfAnalystOpinions": 56,
            "pegRatio": 0.77,
            "priceToSalesTrailing12Months": 24.5,
            "priceToBook": 33.4,
            "enterpriseToRevenue": 24.1,
            "enterpriseToEbitda": 36.0,
        }
    )

    assert metrics["market_cap"] == 1_500_000_000_000
    assert metrics["ttm_eps"] == 8.1
    assert metrics["forward_eps"] is None
    assert metrics["forward_pe"] is None
    assert metrics["analyst_target_median"] == 220.0
    assert metrics["analyst_opinion_count"] == 56
    assert metrics["peg_ratio"] == 0.77
    assert metrics["ev_to_ebitda"] == 36.0


def test_format_metric_value_compacts_large_numbers() -> None:
    assert format_metric_value(1_250_000_000_000) == "1.25T"
    assert format_metric_value(44.2123) == "44.21"
    assert format_metric_value(None) == "N/A"
    assert format_metric_value(float("nan")) == "N/A"


def test_fetch_yfinance_analyst_targets_preserves_info_and_fills_missing_values() -> None:
    class FakeTicker:
        def get_analyst_price_targets(self):
            return {
                "current": 200.0,
                "low": 170.0,
                "high": 300.0,
                "mean": 235.0,
                "median": 230.0,
            }

    metrics = fetch_yfinance_analyst_targets(
        FakeTicker(),
        {
            "analyst_target_mean": 240.0,
            "analyst_opinion_count": 42,
        },
    )

    assert metrics == {
        "analyst_target_low": 170.0,
        "analyst_target_mean": 240.0,
        "analyst_target_median": 230.0,
        "analyst_target_high": 300.0,
        "analyst_opinion_count": 42.0,
    }


def test_normalize_yfinance_metrics_replaces_nan_with_none() -> None:
    metrics = normalize_yfinance_metrics({"trailingPE": float("nan"), "marketCap": 1_000})

    assert metrics["trailing_pe"] is None
    assert metrics["market_cap"] == 1_000


def test_normalize_yfinance_metrics_extracts_last_close() -> None:
    """Most recent traded price comes from regularMarketPrice."""
    metrics = normalize_yfinance_metrics({
        "regularMarketPrice": 138.40,
        "regularMarketPreviousClose": 135.10,
    })
    assert metrics["last_close"] == 138.40
    assert metrics["previous_close"] == 135.10


def test_normalize_yfinance_metrics_falls_back_when_regularMarketPrice_missing() -> None:
    """Delisted/halted symbols may not have regularMarketPrice; fall back."""
    metrics = normalize_yfinance_metrics({"previousClose": 12.34})
    assert metrics["last_close"] == 12.34


def test_coerce_date_handles_datetime_and_iso() -> None:
    assert coerce_date(datetime(2026, 4, 28, tzinfo=timezone.utc)) == date(2026, 4, 28)
    assert coerce_date("2026-04-28T00:00:00+00:00") == date(2026, 4, 28)


def test_compute_rsi_buckets_recent_closes() -> None:
    rising = [100 + idx for idx in range(20)]
    falling = [120 - idx for idx in range(20)]
    mixed = [100, 101, 102, 101, 103, 104, 103, 105, 106, 104, 107, 108, 106, 109, 110]

    assert compute_rsi(rising, 14) == 100.0
    assert compute_rsi(falling, 14) == 0.0
    assert compute_rsi(mixed, 14) is not None
    assert compute_rsi([100, 101], 14) is None


def test_fetch_technical_indicators_resets_after_price_regime_jump() -> None:
    dates = pd.date_range("2026-05-01", periods=42, freq="B")
    pre_split = [240.0 + index for index in range(30)]
    post_split = [11.5 + index * 0.1 for index in range(12)]
    closes = pre_split + post_split
    volumes = [1_000_000] * 30 + [8_000_000] * 12
    for index in range(32, 36):
        volumes[index] = 0
    hist = pd.DataFrame(
        {
            "Open": closes,
            "High": [value + 0.2 for value in closes],
            "Low": [value - 0.2 for value in closes],
            "Close": closes,
            "Volume": volumes,
        },
        index=dates,
    )

    class FakeTicker:
        def history(self, **_kwargs):
            return hist

    metrics = fetch_technical_indicators(FakeTicker())

    assert metrics["technical_history_version"] == TECHNICAL_HISTORY_VERSION
    assert metrics["price_regime_change_date"] == dates[30].date().isoformat()
    assert metrics["price_regime_change_pct"] < -90.0
    assert metrics["price_history_sessions"] == 8
    assert metrics["price_history_as_of_date"] == dates[-1].date().isoformat()
    assert metrics["sma_20"] is None
    assert metrics["rsi_14"] is None
    assert metrics["prior_20d_high"] is None
    assert len(metrics["chart_close_60"]) == 8
    assert max(metrics["chart_close_60"]) < 20.0


def test_fetch_technical_indicators_uses_two_year_history_for_all_moving_averages() -> None:
    dates = pd.date_range("2025-07-01", periods=260, freq="B")
    closes = [100.0 + index for index in range(260)]
    hist = pd.DataFrame(
        {
            "Open": closes,
            "High": [value + 1.0 for value in closes],
            "Low": [value - 1.0 for value in closes],
            "Close": closes,
            "Volume": [1_000_000] * len(closes),
        },
        index=dates,
    )
    requested: dict[str, object] = {}

    class FakeTicker:
        def history(self, **kwargs):
            requested.update(kwargs)
            return hist

    metrics = fetch_technical_indicators(FakeTicker())

    assert requested["period"] == "2y"
    assert requested["auto_adjust"] is True
    assert metrics["technical_history_version"] == TECHNICAL_HISTORY_VERSION
    assert metrics["price_history_sessions"] == 260
    assert metrics["price_history_as_of_date"] == dates[-1].date().isoformat()
    for period in (5, 10, 20, 60, 120, 200, 240):
        expected = sum(closes[-period:]) / period
        assert metrics[f"sma_{period}"] == expected


def test_fetch_technical_indicators_keeps_long_averages_unavailable_when_history_is_short() -> None:
    dates = pd.date_range("2026-01-02", periods=180, freq="B")
    closes = [100.0 + index * 0.2 for index in range(180)]
    hist = pd.DataFrame({"Close": closes}, index=dates)

    class FakeTicker:
        def history(self, **_kwargs):
            return hist

    metrics = fetch_technical_indicators(FakeTicker())

    assert metrics["sma_120"] is not None
    assert metrics["sma_200"] is None
    assert metrics["sma_240"] is None


def test_compute_move_quality_metrics_volume_gap_and_atr() -> None:
    rows = []
    for idx in range(25):
        close = 100.0 + idx
        rows.append({
            "Open": close - 0.5,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": 1_000_000,
        })
    rows[-1]["Open"] = rows[-2]["Close"] * 1.03
    rows[-1]["Close"] = rows[-2]["Close"] * 1.04
    rows[-1]["High"] = rows[-1]["Close"] + 1.0
    rows[-1]["Low"] = rows[-1]["Open"] - 1.0
    rows[-1]["Volume"] = 2_000_000
    hist = pd.DataFrame(rows)

    metrics = compute_move_quality_metrics(hist)

    assert metrics["volume_vs_20d"] == 2.0
    assert metrics["gap_percent"] == 3.0
    assert metrics["atr_20_percent"] is not None
    assert metrics["move_vs_atr"] is not None


def test_compute_right_side_setup_metrics_detects_base_contraction() -> None:
    rows = []
    for idx in range(50):
        if idx < 30:
            close = 105.0 if idx % 2 else 95.0
            spread = 2.0
            volume = 1_000_000
        else:
            close = 100.1 if idx % 2 else 100.0
            spread = 0.2
            volume = 500_000 if idx >= 45 else 1_000_000
        rows.append({
            "Open": close,
            "High": close + spread,
            "Low": close - spread,
            "Close": close,
            "Volume": volume,
        })

    metrics = compute_right_side_setup_metrics(pd.DataFrame(rows))

    assert metrics["atr_contraction_ratio"] is not None
    assert metrics["atr_contraction_ratio"] < 0.8
    assert metrics["bb_width_20_percentile"] is not None
    assert metrics["bb_width_20_percentile"] <= 20.0
    assert metrics["volume_5d_vs_20d"] == 0.5


def test_compute_right_side_setup_metrics_tracks_breakout_retention() -> None:
    rows = [
        {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0, "Volume": 1_000_000}
        for _ in range(45)
    ]
    rows.extend([
        {"Open": 100.5, "High": 104.0, "Low": 100.0, "Close": 103.0, "Volume": 2_000_000},
        {"Open": 103.0, "High": 104.0, "Low": 102.0, "Close": 102.5, "Volume": 1_000_000},
        {"Open": 102.5, "High": 104.0, "Low": 102.0, "Close": 103.0, "Volume": 1_000_000},
        {"Open": 103.0, "High": 104.0, "Low": 102.5, "Close": 103.2, "Volume": 1_000_000},
        {"Open": 103.2, "High": 104.0, "Low": 102.8, "Close": 103.5, "Volume": 1_000_000},
    ])

    metrics = compute_right_side_setup_metrics(pd.DataFrame(rows))

    assert metrics["breakout_days_ago"] == 4.0
    assert metrics["breakout_pivot"] == 101.0
    assert metrics["breakout_hold_pct"] == 2.48
    assert metrics["breakout_volume_vs_20d"] == 2.0

def test_fetch_yfinance_eps_metrics_extracts_estimates_and_revisions() -> None:
    class FakeAnalysis:
        eps_trend = pd.DataFrame(
            [{"current": 11.0, "30daysAgo": 10.0}],
            index=pd.Index(["+1y"], name="period"),
        )
        eps_revisions = pd.DataFrame(
            [{"upLast30days": 12, "downLast30days": 3}],
            index=pd.Index(["+1y"], name="period"),
        )

    class FakeTicker:
        _analysis = FakeAnalysis()

        def get_earnings_estimate(self):
            return pd.DataFrame(
                [{"avg": 10.0}, {"avg": 11.0, "growth": 0.22}],
                index=pd.Index(["0y", "+1y"], name="period"),
            )

        @property
        def revenue_estimate(self):
            return pd.DataFrame(
                [
                    {"avg": 22_000_000_000, "growth": 0.08},
                    {"avg": 80_000_000_000},
                    {"avg": 100_000_000_000, "growth": 0.15},
                ],
                index=pd.Index(["+1q", "0y", "+1y"], name="period"),
            )

        def get_earnings_history(self):
            return pd.DataFrame(
                [
                    {
                        "quarter": "2026-04-27",
                        "epsActual": 1.12,
                        "epsEstimate": 1.00,
                        "surprisePercent": 12.0,
                        "reportedRevenue": 112_000_000_000,
                        "revenueEstimate": 110_000_000_000,
                    }
                ]
            )

    metrics = fetch_yfinance_eps_metrics(FakeTicker(), {"ttm_eps": 9.0, "forward_eps": 10.0})

    assert metrics["next_fy_eps"] == 11.0
    assert metrics["eps_growth_pct"] == 10.0
    assert metrics["fy1_eps_revision_30d"] == 10.0
    assert metrics["fy1_eps_revision_up_30d"] == 12
    assert metrics["fy1_eps_revision_down_30d"] == 3
    assert metrics["next_q_revenue"] == 22_000_000_000
    assert metrics["next_q_revenue_growth_pct"] == 8.0
    assert metrics["next_fy_revenue"] == 100_000_000_000
    assert metrics["revenue_growth_pct"] == 25.0
    assert metrics["latest_eps_surprise_pct"] == 12.0
    assert metrics["latest_revenue_surprise_pct"] == 1.82


def test_fetch_yfinance_eps_metrics_does_not_turn_unverified_forward_eps_into_next_fy() -> None:
    class FakeTicker:
        def get_earnings_estimate(self):
            return None

    metrics = fetch_yfinance_eps_metrics(FakeTicker(), {"ttm_eps": 8.0, "forward_eps": 10.0})

    assert metrics["next_fy_eps"] is None
    assert metrics["eps_growth_pct"] is None
    assert metrics["metric_periods"] == {}


def test_fetch_yfinance_valuation_skips_estimate_fetch_for_crypto(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    class FakeYfTicker:
        def get_info(self):
            raise AssertionError("crypto fundamentals endpoint should not be called")

    monkeypatch.setattr(valuation_mod.yf, "Ticker", lambda _symbol: FakeYfTicker())
    monkeypatch.setattr(
        valuation_mod,
        "fetch_technical_indicators",
        lambda _t, **kw: {"last_close": 60000.0, "previous_close": 59000.0,
                          "rsi_14": 55.0, "chart_close_60": [59000.0, 60000.0]},
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("analyst-estimate fetch should be skipped for crypto")

    monkeypatch.setattr(valuation_mod, "fetch_yfinance_eps_metrics", boom)

    ticker = TickerConfig(symbol="BTC-USD", company_name="Bitcoin", market="crypto")
    snapshot = valuation_mod.fetch_yfinance_valuation(ticker)

    assert snapshot.metrics["last_close"] == 60000.0
    assert snapshot.metrics["market_cap"] is None
    # Estimate keys stay present (as None) so the metrics shape is consistent.
    assert snapshot.metrics["next_fy_eps"] is None
    assert snapshot.metrics["latest_eps_surprise_pct"] is None

def test_fetch_yfinance_valuation_skips_fundamentals_for_etf(monkeypatch) -> None:
    import stock_daily_research.valuation as valuation_mod
    from stock_daily_research.models import TickerConfig

    class FakeYfTicker:
        def get_info(self):
            raise AssertionError("ETF fundamentals endpoint should not be called")

    monkeypatch.setattr(valuation_mod.yf, "Ticker", lambda _symbol: FakeYfTicker())
    monkeypatch.setattr(
        valuation_mod,
        "fetch_technical_indicators",
        lambda _ticker, **kw: {"last_close": 52.4, "previous_close": 51.8,
                               "chart_close_60": [51.8, 52.4], "rsi_14": 51.0},
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("ETF analyst-estimate endpoint should not be called")

    monkeypatch.setattr(valuation_mod, "fetch_yfinance_eps_metrics", boom)

    ticker = TickerConfig(
        symbol="0050.TW",
        company_name="元大台灣50",
        market="twse",
        has_fundamentals=False,
    )
    snapshot = valuation_mod.fetch_yfinance_valuation(ticker)

    assert snapshot.metrics["last_close"] == 52.4
    assert snapshot.metrics["previous_close"] == 51.8
    assert snapshot.metrics["rsi_14"] == 51.0
    assert snapshot.metrics["next_fy_eps"] is None


def test_compute_trend_structure_metrics_uses_prior_sessions_for_breakout_levels() -> None:
    rows = []
    for idx in range(25):
        close = 100.0 + idx
        rows.append({"Open": close - 1, "High": close + 1, "Low": close - 2, "Close": close})
    rows[-1] = {"Open": 139.0, "High": 142.0, "Low": 138.0, "Close": 140.0}
    hist = pd.DataFrame(rows)

    metrics = compute_trend_structure_metrics(hist)

    assert metrics["prior_20d_high"] == 124.0
    assert metrics["prior_20d_low"] == 102.0
    assert metrics["sma_20_slope_5d"] is not None
    assert metrics["sma_20_slope_5d"] > 0
