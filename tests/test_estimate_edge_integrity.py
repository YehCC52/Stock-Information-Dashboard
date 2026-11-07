"""Independent counterexamples for fiscal-period and announcement identity."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from stock_daily_research import valuation


class ObservedNovember(datetime):
    @classmethod
    def now(cls, tz=None):
        observed = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
        return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)


class ReportedTicker:
    _analysis = SimpleNamespace()

    def __init__(self, history, announcements):
        self.history = pd.DataFrame(history)
        self.announcements = pd.DataFrame(announcements)

    def get_earnings_estimate(self):
        return None

    def get_earnings_history(self):
        return self.history

    def get_earnings_dates(self, **kwargs):
        return self.announcements


@pytest.mark.parametrize("announcement_date", ["2026-04-20", "2026-09-30"])
def test_equal_actual_eps_or_calendar_date_cannot_identify_a_fiscal_quarter(monkeypatch, announcement_date):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    ticker = ReportedTicker(
        [{"quarter": "2026-09-30", "epsActual": 2.0}],
        [{"Earnings Date": announcement_date, "Reported EPS": 2.0,
          "EPS Estimate": 1.0, "Surprise(%)": 100.0}],
    )
    result = valuation.fetch_yfinance_eps_metrics(ticker)
    assert result["latest_reported_eps"] == 2.0
    assert result["latest_eps_estimate"] is None
    assert result["latest_eps_surprise_pct"] is None
    assert "latest_eps_estimate" not in result["metric_periods"]
    assert "latest_eps_surprise_pct" not in result["metric_periods"]


def test_complete_history_eps_record_stays_coherent_beside_other_announcement(monkeypatch):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    ticker = ReportedTicker(
        [{"quarter": "2026-09-30", "epsActual": 2.0, "epsEstimate": 1.6}],
        [{"Earnings Date": "2026-04-20", "Reported EPS": 2.0,
          "EPS Estimate": 1.0, "Surprise(%)": 100.0}],
    )
    result = valuation.fetch_yfinance_eps_metrics(ticker)
    assert result["latest_reported_eps"] == 2.0
    assert result["latest_eps_estimate"] == 1.6
    assert result["latest_eps_surprise_pct"] == 25.0


def test_announcement_can_supply_one_complete_eps_record_when_history_has_no_actual(monkeypatch):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    ticker = ReportedTicker(
        [{"quarter": "2026-09-30", "epsEstimate": 99.0}],
        [{"Earnings Date": "2026-10-20", "Reported EPS": 3.0, "EPS Estimate": 2.0}],
    )
    result = valuation.fetch_yfinance_eps_metrics(ticker)
    assert result["latest_reported_eps"] == 3.0
    assert result["latest_eps_estimate"] == 2.0
    assert result["latest_eps_surprise_pct"] == 50.0
    assert result["metric_periods"]["latest_eps_surprise_pct"] == "LATEST_REPORTED_QUARTER"


@pytest.mark.parametrize("periods", [
    ["Dec 2020", "Mar 2021", "Jun 2021", "Sep 2021"],
    ["Dec 2028", "Mar 2029", "Jun 2029", "Sep 2029"],
    ["Sep 2026", "Dec 2026", "Mar 2027", "Jun 2027"],
])
def test_four_consecutive_forecasts_without_current_horizon_are_not_ntm(monkeypatch, periods):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    rows = [{"type": "UpcomingQuarter", "period": period, "consensus": 5.0}
            for period in periods]
    result = valuation._nasdaq_eps_metrics({"data": {"earningsPerShare": rows}})
    assert "forward_eps" not in result
    assert "forward_eps" not in result["metric_periods"]


def test_current_consecutive_forecasts_can_anchor_ntm_without_actual_history(monkeypatch):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    rows = [{"type": "UpcomingQuarter", "period": period, "consensus": value}
            for period, value in [("Dec 2026", 1.), ("Mar 2027", 2.),
                                  ("Jun 2027", 3.), ("Sep 2027", 4.)]]
    result = valuation._nasdaq_eps_metrics({"data": {"earningsPerShare": rows}})
    assert result["forward_eps"] == 10.0
    assert result["metric_periods"]["forward_eps"] == "NTM"
    assert result.get("next_fy_eps") is None


def test_recorded_mstr_actuals_and_rolling_forecasts_remain_unchanged(monkeypatch):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    actuals = [("Dec 2025", -42.93, 46.02), ("Mar 2026", -38.25, -3.41),
               ("Jun 2026", -24.45, 52.04), ("Sep 2026", 44.75, 21.5)]
    forecasts = [("Dec 2026", 24.9), ("Mar 2027", 11.11),
                 ("Jun 2027", 15.65), ("Sep 2027", 9.15)]
    rows = ([{"type": "PreviousQuarter", "period": period,
              "earnings": actual, "consensus": estimate}
             for period, actual, estimate in actuals]
            + [{"type": "UpcomingQuarter", "period": period, "consensus": estimate}
               for period, estimate in forecasts])
    result = valuation._nasdaq_eps_metrics({"data": {"earningsPerShare": rows[::-1]}})
    assert result["forward_eps"] == 60.81
    assert result["ttm_eps"] == -60.88
    assert result["latest_reported_eps"] == 44.75
    assert result["latest_eps_estimate"] == 21.5
    assert result.get("next_fy_eps") is None


@pytest.mark.parametrize("periods", [
    ["Dec 2020", "Mar 2021", "Jun 2021", "Sep 2021"],
    ["Dec 2024", "Mar 2025", "Jun 2025", "Sep 2025"],
    ["Mar 2026", "Jun 2026", "Sep 2026", "Dec 2026"],
])
def test_old_or_future_actual_series_cannot_become_current_ttm_or_latest(monkeypatch, periods):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    rows = [{"type": "PreviousQuarter", "period": period, "earnings": 99., "consensus": 1.}
            for period in periods]
    result = valuation._nasdaq_eps_metrics({"data": {"earningsPerShare": rows}})
    for key in ("ttm_eps", "latest_reported_eps", "latest_eps_estimate", "latest_eps_surprise_pct"):
        assert key not in result
        assert key not in result["metric_periods"]
        assert key in result["unverified_period_fields"]
    assert result["period_warnings"]


def test_fresh_placeholder_does_not_make_obsolete_actual_eps_current(monkeypatch):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    rows = [{"type": "PreviousQuarter", "period": "Sep 2021", "earnings": 99., "consensus": 1.},
            {"type": "PreviousQuarter", "period": "Sep 2026", "earnings": None}]
    result = valuation._nasdaq_eps_metrics({"data": {"earningsPerShare": rows}})
    assert "latest_reported_eps" not in result


def test_source_freshness_window_keeps_annual_reporting_lag_available(monkeypatch):
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    periods = ["Jun 2025", "Sep 2025", "Dec 2025", "Mar 2026"]
    rows = [{"type": "PreviousQuarter", "period": period, "earnings": 2., "consensus": 1.}
            for period in periods]
    result = valuation._nasdaq_eps_metrics({"data": {"earningsPerShare": rows}})
    assert result["ttm_eps"] == 8.
    assert result["latest_reported_eps"] == 2.
    assert result["reported_eps_period"] == "2026-03"


def test_stale_reported_eps_does_not_discard_fresh_summary_fields(monkeypatch):
    from stock_daily_research.models import TickerConfig
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    rows = [{"type": "PreviousQuarter", "period": period, "earnings": 99., "consensus": 1.}
            for period in ["Dec 2020", "Mar 2021", "Jun 2021", "Sep 2021"]]
    def get(url, **kwargs):
        if "/summary" in url:
            return {"data": {"summaryData": {"MarketCap": {"value": "1000000"},
                "OneYrTarget": {"value": "$20.00"}}}}
        return {"data": {"earningsPerShare": rows}}
    monkeypatch.setattr(valuation, "_nasdaq_get_json", get)
    snapshot = valuation.fetch_nasdaq_us_fundamentals(TickerConfig("MSTR", "Strategy"))
    assert snapshot.metrics["market_cap"] == 1_000_000.
    assert snapshot.metrics["analyst_target_mean"] == 20.
    assert snapshot.metrics["reported_eps_period"] == "2021-09"
    assert snapshot.metrics["reported_eps_age_months"] == 62
    assert snapshot.metrics["period_warnings"]
    assert "latest_reported_eps" not in snapshot.metrics


def test_stale_period_metadata_alone_is_not_a_usable_fundamental_snapshot(monkeypatch):
    from stock_daily_research.models import TickerConfig
    monkeypatch.setattr(valuation, "datetime", ObservedNovember)
    rows = [{"type": "PreviousQuarter", "period": "Sep 2021", "earnings": 99.}]
    def get(url, **kwargs):
        return {"data": {"summaryData": {}}} if "/summary" in url else {"data": {"earningsPerShare": rows}}
    monkeypatch.setattr(valuation, "_nasdaq_get_json", get)
    with pytest.raises(ValueError, match="no usable fields"):
        valuation.fetch_nasdaq_us_fundamentals(TickerConfig("MSTR", "Strategy"))
