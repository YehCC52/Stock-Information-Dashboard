"""Explicit periods for provider estimates; missing evidence is unavailable."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from math import isfinite
import re

from .position_basis import position_on_price_date
from .models import DailyReport, TickerReport

PERIOD_SCHEMA_VERSION = 1
PERIOD_REQUIREMENTS = {
    "forward_eps": {"NTM"}, "forward_pe": {"NTM"},
    "next_fy_eps": {"NEXT_FY"}, "next_fy_revenue": {"NEXT_FY"},
    "eps_growth_pct": {"NEXT_FY_VS_CURRENT_FY"},
    "revenue_growth_pct": {"NEXT_FY_VS_CURRENT_FY"},
    "fy1_eps_revision_30d": {"NEXT_FY"},
    "fy1_eps_revision_up_30d": {"NEXT_FY"},
    "fy1_eps_revision_down_30d": {"NEXT_FY"},
    "fy1_revenue_revision_30d": {"NEXT_FY"},
    "next_q_revenue": {"NEXT_QUARTER"},
    "next_q_revenue_growth_pct": {"NEXT_QUARTER"},
    "next_q_revenue_revision_30d": {"NEXT_QUARTER"},
}
NASDAQ_REPORTED_PERIODS = {
    "ttm_eps": "TTM", "latest_reported_eps": "LATEST_REPORTED_QUARTER",
    "latest_eps_estimate": "LATEST_REPORTED_QUARTER",
    "latest_eps_surprise_pct": "LATEST_REPORTED_QUARTER",
}
NASDAQ_REPORTED_MAX_AGE_MONTHS = 8


def metric_period(metrics: dict, key: str) -> str | None:
    periods = metrics.get("metric_periods")
    version = metrics.get("period_schema_version")
    if isinstance(version, bool) or version != PERIOD_SCHEMA_VERSION or not isinstance(periods, dict):
        return None
    value = periods.get(key)
    return value if isinstance(value, str) else None


def reported_quarter_is_current(quarter: object, observed_on: object) -> bool:
    """Check the source's fiscal month against the original observation day."""
    if not isinstance(quarter, str) or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", quarter):
        return False
    try:
        month = date.fromisoformat(f"{quarter}-01")
        observed = date.fromisoformat(str(observed_on))
    except (ValueError, TypeError):
        return False
    age = (observed.year-month.year)*12+observed.month-month.month
    return 0 <= age <= NASDAQ_REPORTED_MAX_AGE_MONTHS


def reported_period_evidence(metrics: dict, key: str, observed_on: date | None = None) -> str | None:
    """A period must belong to this value, not another field's snapshot."""
    periods = metrics.get("reported_eps_periods")
    quarter = periods.get(key) if isinstance(periods, dict) else None
    dates = metrics.get("fundamentals_as_of_dates")
    original_day = dates.get(key) if isinstance(dates, dict) and key in dates else (
        observed_on or metrics.get("reported_eps_observed_on")
    )
    return quarter if (key in NASDAQ_REPORTED_PERIODS
                       and metric_period(metrics, key) == NASDAQ_REPORTED_PERIODS[key]
                       and reported_quarter_is_current(quarter, original_day)) else None


def sanitize_period_metrics(metrics: dict, source: str = "", *, observed_on: date | None = None) -> dict:
    result = dict(metrics)
    periods = result.get("metric_periods")
    periods = dict(periods) if isinstance(periods, dict) else {}
    origins = result.get("fundamentals_sources")
    origins = origins if isinstance(origins, dict) else {}
    rejected = set(result.get("unverified_period_fields") or [])
    def numeric(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
    for key, allowed in PERIOD_REQUIREMENTS.items():
        if result.get(key) is not None and (metric_period(metrics, key) not in allowed or not numeric(result[key])):
            result[key] = None
            periods.pop(key, None)
            rejected.add(key)
    for key in NASDAQ_REPORTED_PERIODS:
        origin = str(origins.get(key) or source)
        if ("nasdaq" in origin.lower() and result.get(key) is not None
                and (not reported_period_evidence(metrics, key, observed_on) or not numeric(result[key]))):
            result[key] = None
            periods.pop(key, None)
            rejected.add(key)
    if ("nasdaq" in str(origins.get("trailing_pe") or source).lower()
            and result.get("trailing_pe") is not None and result.get("ttm_eps") is None):
        result["trailing_pe"] = None
        periods.pop("trailing_pe", None)
        rejected.add("trailing_pe")
    # The same period must travel with a derived multiple, including cached
    # values whose original provider used an intraday price.
    close, eps = result.get("last_close"), result.get("forward_eps")
    if (metric_period(metrics, "forward_eps") == "NTM"
            and isinstance(close, (int, float)) and not isinstance(close, bool) and isfinite(close) and close > 0
            and isinstance(eps, (int, float)) and not isinstance(eps, bool) and isfinite(eps)):
        result["forward_pe"] = round(close/eps, 4) if eps > 0 else None
        if eps > 0:
            periods["forward_pe"] = "NTM"
            rejected.discard("forward_pe")
    result["metric_periods"] = periods
    result["period_schema_version"] = PERIOD_SCHEMA_VERSION
    result["unverified_period_fields"] = sorted(key for key in rejected if result.get(key) is None)
    return result


def validated_ticker(item: TickerReport) -> TickerReport:
    if item.valuation is None:
        return position_on_price_date(item)
    metrics = sanitize_period_metrics(item.valuation.metrics, item.valuation.source, observed_on=item.valuation.as_of_date)
    return position_on_price_date(replace(item, valuation=replace(item.valuation, metrics=metrics)))


def validated_report(report: DailyReport) -> DailyReport:
    return replace(report, ticker_reports=[validated_ticker(item) for item in report.ticker_reports])
