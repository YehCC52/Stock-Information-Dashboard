"""Period expectations authored independently from provider normalization."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from stock_daily_research.valuation import (
    _nasdaq_eps_metrics, fetch_yfinance_eps_metrics, normalize_yfinance_metrics,
)


@pytest.fixture(autouse=True)
def recorded_observation_clock(monkeypatch):
    from stock_daily_research import valuation

    class RecordedObservation(datetime):
        @classmethod
        def now(cls, tz=None):
            observed = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    monkeypatch.setattr(valuation, "datetime", RecordedObservation)


# Recorded public MSTR EPS response, 2026-11-06. Quarter dates matter: these
# forecasts span two calendar years and do not constitute a full fiscal year.
MSTR_QUARTERS = [
    {"type": "PreviousQuarter", "period": "Dec 2025", "consensus": 46.02, "earnings": -42.93},
    {"type": "PreviousQuarter", "period": "Mar 2026", "consensus": -3.41, "earnings": -38.25},
    {"type": "PreviousQuarter", "period": "Jun 2026", "consensus": 52.04, "earnings": -24.45},
    {"type": "PreviousQuarter", "period": "Sep 2026", "consensus": 21.5, "earnings": 44.75},
    {"type": "UpcomingQuarter", "period": "Dec 2026", "consensus": 24.9, "earnings": 0.0},
    {"type": "UpcomingQuarter", "period": "Mar 2027", "consensus": 11.11, "earnings": 0.0},
    {"type": "UpcomingQuarter", "period": "Jun 2027", "consensus": 15.65, "earnings": 0.0},
    {"type": "UpcomingQuarter", "period": "Sep 2027", "consensus": 9.15, "earnings": 0.0},
]


def nasdaq(rows):
    return _nasdaq_eps_metrics({"data": {"earningsPerShare": rows}})


@pytest.mark.parametrize("order", [list(range(8)), list(reversed(range(8))), [5, 0, 7, 2, 6, 3, 4, 1]])
def test_recorded_quarters_are_rolling_not_next_fiscal_year_and_latest_is_latest(order):
    metrics = nasdaq([MSTR_QUARTERS[index] for index in order])
    assert metrics["forward_eps"] == 60.81
    assert metrics["ttm_eps"] == -60.88
    assert metrics.get("next_fy_eps") is None
    assert metrics["latest_reported_eps"] == 44.75
    assert metrics["latest_eps_estimate"] == 21.5
    assert metrics["latest_eps_surprise_pct"] == 108.14
    assert metrics["period_schema_version"] == 1
    assert metrics["metric_periods"] == {
        "forward_eps": "NTM", "ttm_eps": "TTM",
        "latest_reported_eps": "LATEST_REPORTED_QUARTER",
        "latest_eps_estimate": "LATEST_REPORTED_QUARTER",
        "latest_eps_surprise_pct": "LATEST_REPORTED_QUARTER",
    }


def test_nasdaq_exact_duplicates_do_not_inflate_a_four_quarter_sum():
    assert nasdaq(MSTR_QUARTERS+[dict(MSTR_QUARTERS[4])]) == nasdaq(MSTR_QUARTERS)


@pytest.mark.parametrize("index,field", [(0, "earnings"), (4, "consensus")])
def test_nasdaq_conflicting_values_for_one_quarter_are_rejected(index, field):
    conflict = {**MSTR_QUARTERS[index], field: 999}
    with pytest.raises(ValueError, match="conflicting"):
        nasdaq(MSTR_QUARTERS+[conflict])


@pytest.mark.parametrize("bad_period", [None, "", "Q1 2027", "Marble 2027", "2027-03-31"])
def test_unknown_quarter_period_cannot_be_added_to_ntm(bad_period):
    rows = deepcopy(MSTR_QUARTERS)
    rows[5]["period"] = bad_period
    assert "forward_eps" not in nasdaq(rows)


@pytest.mark.parametrize("index", [0, 1, 4, 5])
def test_missing_quarter_prevents_its_annual_total(index):
    rows = [row for n, row in enumerate(MSTR_QUARTERS) if n != index]
    metrics = nasdaq(rows)
    assert ("ttm_eps" if index < 4 else "forward_eps") not in metrics


def test_four_forecasts_after_a_missing_nearest_quarter_are_not_ntm():
    rows = MSTR_QUARTERS[:4]+MSTR_QUARTERS[5:]+[
        {"type": "UpcomingQuarter", "period": "Dec 2027", "consensus": 99},
    ]
    assert "forward_eps" not in nasdaq(rows)


def test_first_four_future_and_latest_four_actual_periods_are_selected():
    rows = [{"type": "PreviousQuarter", "period": "Sep 2025", "earnings": 1000}]+MSTR_QUARTERS+[
        {"type": "UpcomingQuarter", "period": "Dec 2027", "consensus": 1000}]
    metrics = nasdaq(rows)
    assert metrics["ttm_eps"] == -60.88
    assert metrics["forward_eps"] == 60.81


def test_future_quarters_cannot_be_presented_as_already_reported():
    rows = [{"type": "PreviousQuarter", "period": period, "earnings": 999}
            for period in ("Dec 2035", "Mar 2036", "Jun 2036", "Sep 2036")]
    metrics = nasdaq(rows)
    assert "ttm_eps" not in metrics
    assert "latest_reported_eps" not in metrics


def test_period_metadata_alone_is_not_a_successful_fundamentals_response(monkeypatch):
    import stock_daily_research.valuation as provider
    from stock_daily_research.models import TickerConfig
    def get(url, **kwargs):
        return {"data": {"earningsPerShare": []}} if url == provider.NASDAQ_EPS_URL.format(symbol="META") else {"data": {"summaryData": {}}}
    monkeypatch.setattr(provider, "_nasdaq_get_json", get)
    with pytest.raises(ValueError, match="no usable fields"):
        provider.fetch_nasdaq_us_fundamentals(TickerConfig("META", "Meta"))


@pytest.mark.parametrize("bad", [None, "NaN", "inf", True])
def test_missing_or_invalid_quarter_value_cannot_skip_to_a_later_horizon(bad):
    rows = deepcopy(MSTR_QUARTERS)
    rows[4]["consensus"] = bad
    rows.append({"type": "UpcomingQuarter", "period": "Dec 2027", "consensus": 999})
    assert "forward_eps" not in nasdaq(rows)


def frame(values):
    return pd.DataFrame.from_dict(values, orient="index") if values is not None else None


class Ticker:
    def __init__(self, *, eps=None, trend=None, revisions=None, revenue=None, reported=None):
        self._eps = frame(eps)
        self._analysis = SimpleNamespace(eps_trend=frame(trend), eps_revisions=frame(revisions))
        self.revenue_estimate = frame(revenue)
        self.reported = reported
    def get_earnings_estimate(self): return self._eps
    def get_earnings_history(self): return self.reported
    def get_earnings_dates(self, **kwargs): return None


def test_current_periods_and_bare_forward_values_never_fill_next_periods():
    ticker = Ticker(eps={"0y": {"avg": 100, "growth": 9}},
        trend={"0y": {"current": 100, "30daysAgo": 1}},
        revisions={"0y": {"upLast30days": 99, "downLast30days": 88}},
        revenue={"0q": {"avg": 1000, "growth": 9}, "0y": {"avg": 5000, "growth": 9}})
    metrics = fetch_yfinance_eps_metrics(ticker, {"forward_eps": 999, "ttm_eps": 1})
    for key in ("next_fy_eps", "eps_growth_pct", "fy1_eps_revision_30d", "fy1_eps_revision_up_30d",
                "fy1_eps_revision_down_30d", "next_q_revenue", "next_q_revenue_growth_pct",
                "next_fy_revenue", "revenue_growth_pct"):
        assert metrics[key] is None, key
    assert metrics["metric_periods"] == {}


def test_annual_and_quarterly_rows_keep_distinct_period_markers_and_growth_base():
    ticker = Ticker(eps={"0y": {"avg": 10}, "+1y": {"avg": 12, "growth": 999}},
        trend={"+1y": {"current": 12, "30daysAgo": 10}},
        revisions={"+1y": {"upLast30days": 0, "downLast30days": 2}},
        revenue={"0y": {"avg": 100}, "+1y": {"avg": 125, "growth": 999},
                 "+1q": {"avg": 30, "growth": 0.1}})
    metrics = fetch_yfinance_eps_metrics(ticker, {"ttm_eps": 1, "forward_eps": 999})
    assert metrics["next_fy_eps"] == 12
    assert metrics["eps_growth_pct"] == 20
    assert metrics["fy1_eps_revision_30d"] == 20
    assert metrics["fy1_eps_revision_up_30d"] == 0
    assert metrics["next_fy_revenue"] == 125
    assert metrics["revenue_growth_pct"] == 25
    assert metrics["next_q_revenue"] == 30
    assert metrics["next_q_revenue_growth_pct"] == pytest.approx(10)
    assert metrics["metric_periods"]["eps_growth_pct"] == "NEXT_FY_VS_CURRENT_FY"
    assert metrics["metric_periods"]["revenue_growth_pct"] == "NEXT_FY_VS_CURRENT_FY"
    assert metrics["metric_periods"]["next_q_revenue"] == "NEXT_QUARTER"
    assert metrics["metric_periods"]["next_fy_eps"] == "NEXT_FY"
    assert metrics["metric_periods"]["fy1_eps_revision_up_30d"] == "NEXT_FY"


@pytest.mark.parametrize("base", [0, -10, None])
def test_growth_requires_a_positive_current_fiscal_year_base(base):
    metrics = fetch_yfinance_eps_metrics(Ticker(eps={"0y": {"avg": base}, "+1y": {"avg": 12, "growth": 999}}))
    assert metrics["next_fy_eps"] == 12
    assert metrics["eps_growth_pct"] is None
    assert "eps_growth_pct" not in metrics["metric_periods"]


@pytest.mark.parametrize("field,left,right", [("currency", "USD", "TWD"), ("methodology", "gaap", "normalized")])
def test_different_currency_or_earnings_basis_prevents_comparison(field, left, right):
    metrics = fetch_yfinance_eps_metrics(Ticker(eps={"0y": {"avg": 10, field: left}, "+1y": {"avg": 12, field: right}}))
    assert metrics["eps_growth_pct"] is None


def test_trend_without_annual_estimate_can_supply_next_fy_but_not_growth():
    metrics = fetch_yfinance_eps_metrics(Ticker(trend={"+1y": {"current": 12, "30daysAgo": 10}}))
    assert metrics["next_fy_eps"] == 12
    assert metrics["fy1_eps_revision_30d"] == 20
    assert metrics["eps_growth_pct"] is None


def test_conflicting_current_trend_does_not_attach_revision_to_a_different_value():
    metrics = fetch_yfinance_eps_metrics(Ticker(eps={"+1y": {"avg": 12}}, trend={"+1y": {"current": 99, "30daysAgo": 10}}))
    assert metrics["next_fy_eps"] == 12
    assert metrics["fy1_eps_revision_30d"] is None


def test_duplicate_period_in_analysis_table_is_unavailable():
    ticker = Ticker()
    ticker._eps = pd.DataFrame([{"avg": 12}, {"avg": 99}], index=["+1y", "+1y"])
    assert fetch_yfinance_eps_metrics(ticker)["next_fy_eps"] is None


def test_quote_info_cannot_create_a_named_forward_period():
    metrics = normalize_yfinance_metrics({"forwardEps": 99, "forwardPE": 1, "trailingEps": 5, "trailingPE": 20})
    assert metrics["forward_eps"] is None and metrics["forward_pe"] is None
    assert metrics["ttm_eps"] == 5
    assert metrics["metric_periods"] == {"ttm_eps": "TTM", "trailing_pe": "TTM"}


def test_future_or_unreported_rows_do_not_become_latest_reported_metrics():
    future = (datetime.now(timezone.utc)+timedelta(days=365)).date().isoformat()
    ticker = Ticker(reported=pd.DataFrame([{"quarter": future, "epsActual": 99, "epsEstimate": 1}]))
    metrics = fetch_yfinance_eps_metrics(ticker)
    assert metrics["latest_reported_eps"] is None
    assert metrics["latest_eps_estimate"] is None
    ticker.reported = pd.DataFrame([{"quarter": "2026-09-30", "epsEstimate": 99}])
    metrics = fetch_yfinance_eps_metrics(ticker)
    assert metrics["latest_eps_estimate"] is None


def test_latest_reported_metric_periods_require_a_dated_actual():
    ticker = Ticker(reported=pd.DataFrame([
        {"quarter": "2026-03-31", "epsActual": 1, "epsEstimate": 1},
        {"quarter": "2026-09-30", "epsActual": 3, "epsEstimate": 2},
    ]))
    metrics = fetch_yfinance_eps_metrics(ticker)
    assert metrics["latest_reported_eps"] == 3
    assert metrics["latest_eps_surprise_pct"] == 50
    assert metrics["metric_periods"]["latest_reported_eps"] == "LATEST_REPORTED_QUARTER"
