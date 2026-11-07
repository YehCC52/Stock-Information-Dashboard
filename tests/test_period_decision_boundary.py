"""Independent expected values at the estimate-to-decision boundary."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from stock_daily_research.models import DailyReport, TickerConfig, TickerReport, ValuationSnapshot
from stock_daily_research.period_contract import sanitize_period_metrics
from stock_daily_research.report import eps_outlook, valuation_pe_display, render_html_report, stock_health_for_report, ticker_insights
from stock_daily_research.market_sessions import execution_price_integrity


AT = datetime(2026, 11, 6, 1, tzinfo=timezone.utc)


def item(metrics, source="controlled"):
    return TickerReport(TickerConfig("MSTR", "Strategy"), [], [],
        ValuationSnapshot("MSTR", date(2026,11,5), source, metrics, AT), None)


def test_recorded_cross_year_ntm_is_not_fiscal_year_or_turnaround_claim(monkeypatch):
    import stock_daily_research.valuation as provider
    from test_estimate_provider_periods import MSTR_QUARTERS
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return AT
    monkeypatch.setattr(provider, "datetime", Clock)
    data = provider._nasdaq_eps_metrics({"data": {"earningsPerShare": MSTR_QUARTERS}})
    row = item({**data, "last_close": 129.3}, "Nasdaq EPS")
    display = eps_outlook(row, date(2026,11,6))
    assert display["value_label"] == "TTM -60.88／NTM 60.81"
    assert display["growth"] is None
    assert display["signal_label"] == "TTM 虧損"
    pe = valuation_pe_display(row, date(2026,11,6))
    assert pe["basis"] == "NTM"
    assert pe["value"] == pytest.approx(129.3/60.81, abs=.0001)
    assert data["latest_reported_eps"] == 44.75
    assert data["latest_eps_surprise_pct"] == 108.14
    assert data.get("next_fy_eps") is None


def test_unknown_legacy_estimates_do_not_reach_display_or_positive_growth():
    row = item({"last_close": 100, "ttm_eps": 5, "trailing_pe": 20,
        "forward_eps": 999, "next_fy_eps": 999, "forward_pe": .1, "eps_growth_pct": 9999})
    outlook = eps_outlook(row, date(2026,11,6))
    assert outlook["value_label"] == "TTM 5.00"
    assert outlook["growth"] is None
    assert valuation_pe_display(row, date(2026,11,6))["basis"] == "TTM"
    html = render_html_report(DailyReport(date(2026,11,6), AT, [row]))
    assert "9999" not in html
    assert "EPS（TTM→FY1）" not in html


@pytest.mark.parametrize("bad", [float('inf'), float('-inf'), float('nan'), True, "999"])
def test_period_marker_does_not_make_invalid_number_usable(bad):
    data = {"next_fy_eps": bad, "period_schema_version": 1,
            "metric_periods": {"next_fy_eps": "NEXT_FY"}}
    assert sanitize_period_metrics(data)["next_fy_eps"] is None


def test_boolean_schema_cannot_verify_an_estimate():
    data = {"next_fy_eps": 999, "period_schema_version": True,
            "metric_periods": {"next_fy_eps": "NEXT_FY"}}
    assert sanitize_period_metrics(data)["next_fy_eps"] is None


def test_failed_price_gate_hides_framework_and_health_operator_actions():
    from test_execution_data_integrity import candidate, report
    row = candidate()
    values = row.valuation.metrics["chart_close_60"]
    row.valuation.metrics.update({"chart_high_60": [v+1 for v in values],
        "chart_low_60": [v-1 for v in values], "chart_volume_60": [1_000_000]*len(values),
        "price_history_complete": False})
    context = report(row)
    guard = execution_price_integrity(context, row)
    assert guard["passed"] is False
    assert stock_health_for_report(context, row)["action"] == "資料未確認，暫停操作判斷"
    assert ticker_insights(row, context.report_date, price_guard=guard)["framework"] is None
    html = render_html_report(context)
    assert "確認突破守穩與量能延續，再依計畫分批。" not in html
    assert "資料未確認，暫停操作判斷" in html


@pytest.mark.parametrize("problem", ["relative-only", "rolled-quarter", "old-unverified", "nonfinite"])
def test_historical_revenue_revision_requires_same_absolute_fiscal_period(problem):
    from copy import deepcopy
    from stock_daily_research.runner import _fill_revision_metric
    current = {"next_q_revenue": 55., "period_schema_version": 1,
        "metric_periods": {"next_q_revenue": "NEXT_QUARTER"},
        "metric_period_ends": {"next_q_revenue": "2027-03-31"}}
    prior = deepcopy(current)
    prior["next_q_revenue"] = 50.
    if problem == "relative-only": prior.pop("metric_period_ends")
    if problem == "rolled-quarter": prior["metric_period_ends"]["next_q_revenue"] = "2026-12-31"
    if problem == "old-unverified": prior.pop("period_schema_version")
    if problem == "nonfinite": prior["next_q_revenue"] = float('inf')
    _fill_revision_metric(current, prior, "next_q_revenue", "next_q_revenue_revision_30d")
    assert current.get("next_q_revenue_revision_30d") is None


@pytest.mark.parametrize("age,expected", [(30, 10.), (40, None), (120, None)])
def test_30d_revision_does_not_use_arbitrarily_old_history(tmp_path, age, expected):
    from stock_daily_research.runner import _apply_estimate_revision_history
    from stock_daily_research.storage import init_db, save_valuation
    today = date(2026, 11, 6)
    period = {"period_schema_version": 1, "metric_periods": {"next_q_revenue": "NEXT_QUARTER"},
        "metric_period_ends": {"next_q_revenue": "2027-03-31"}}
    current = item({**period, "next_q_revenue": 55.})
    prior = ValuationSnapshot("MSTR", today-timedelta(days=age), "controlled",
        {**period, "next_q_revenue": 50.}, AT)
    with init_db(tmp_path/"history.sqlite3") as conn:
        save_valuation(conn, prior)
        updated = _apply_estimate_revision_history(conn, [current], today)[0]
    assert updated.valuation.metrics.get("next_q_revenue_revision_30d") == expected
