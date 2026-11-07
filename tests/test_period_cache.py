"""Cache provenance cannot manufacture a verified estimate period."""
from datetime import date, datetime, timezone

import pytest

from stock_daily_research.models import ValuationSnapshot
from stock_daily_research.storage import (
    init_db, save_valuation, load_latest_valuation_snapshot,
    load_latest_valuation_metrics, load_latest_provenanced_valuation_metrics,
)

DAY = date(2026, 11, 5)
AT = datetime(2026, 11, 6, tzinfo=timezone.utc)
PRICE_SOURCE = "Nasdaq 公開歷史日線（美股價格備援）"


def save(conn, metrics, *, when=DAY, source="yfinance"):
    save_valuation(conn, ValuationSnapshot("META", when, source, metrics, AT))


def verified(**periods):
    return {"period_schema_version": 1, "metric_periods": periods}


@pytest.mark.parametrize("provenanced", [False, True])
def test_cache_contract_opt_in_keeps_original_date_source_and_period(tmp_path, provenanced):
    original = date(2026, 11, 1)
    metrics = {"forward_eps": 10.0, **verified(forward_eps="NTM")}
    source = PRICE_SOURCE if provenanced else "yfinance"
    if provenanced:
        metrics.update({"fundamentals_as_of_dates": {"forward_eps": original.isoformat()},
                        "fundamentals_sources": {"forward_eps": "yfinance"}})
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, metrics, when=DAY if provenanced else original, source=source)
        loader = load_latest_provenanced_valuation_metrics if provenanced else load_latest_valuation_metrics
        options = {"included_sources": [source]} if provenanced else {}
        args = dict(ticker="META", metric_names=["forward_eps"], before_or_on=DAY,
                    after_or_on=original, **options)
        assert loader(conn, **args) == {"forward_eps": (10., original, "yfinance")}
        assert loader(conn, **args, period_contract=True) == {"forward_eps": (10., original, "yfinance", "NTM")}
        assert loader(conn, **{**args, "after_or_on": date(2026,11,2)}, period_contract=True) == {}


@pytest.mark.parametrize("provenanced", [False, True])
@pytest.mark.parametrize("metadata", [
    {}, {"period_schema_version": 1}, {"metric_periods": {"forward_eps": "NTM"}},
    {"period_schema_version": 0, "metric_periods": {"forward_eps": "NTM"}},
    {"period_schema_version": 2, "metric_periods": {"forward_eps": "NTM"}},
    {"period_schema_version": True, "metric_periods": {"forward_eps": "NTM"}},
    {"period_schema_version": 1, "metric_periods": ["NTM"]},
    {"period_schema_version": 1, "metric_periods": {"forward_eps": "NEXT_FY"}},
])
def test_dated_forecast_without_correct_period_cannot_be_revived(tmp_path, provenanced, metadata):
    metrics = {"forward_eps": 10.0, **metadata}
    source = PRICE_SOURCE if provenanced else "yfinance"
    if provenanced:
        metrics.update({"fundamentals_as_of_dates": {"forward_eps": "2026-11-01"},
                        "fundamentals_sources": {"forward_eps": "yfinance"}})
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, metrics, source=source)
        loader = load_latest_provenanced_valuation_metrics if provenanced else load_latest_valuation_metrics
        options = {"included_sources": [source]} if provenanced else {}
        args = dict(ticker="META", metric_names=["forward_eps"], before_or_on=DAY, **options)
        assert loader(conn, **args)["forward_eps"][0] == 10
        assert loader(conn, **args, period_contract=True) == {}


def test_period_metadata_cannot_be_borrowed_from_another_source_or_date(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"forward_eps": 999.0})
        save(conn, {"forward_eps": 10.0, **verified(forward_eps="NTM")}, source="different source")
        # A later metadata-only response has no matching estimate observation.
        save(conn, verified(forward_eps="NTM"), when=date(2026,11,6))
        assert load_latest_valuation_metrics(
            conn, "META", metric_names=["forward_eps"], before_or_on=date(2026,11,6),
            excluded_sources=["different source"], period_contract=True,
        ) == {}


def test_newer_unverified_value_does_not_hide_recent_verified_fallback(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"forward_eps": 10., **verified(forward_eps="NTM")}, when=date(2026,11,1))
        save(conn, {"forward_eps": 999.})
        result = load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"],
            before_or_on=DAY, after_or_on=date(2026,11,1), period_contract=True)
        assert result == {"forward_eps": (10., date(2026,11,1), "yfinance", "NTM")}
        assert load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"],
            before_or_on=DAY, after_or_on=date(2026,11,2), period_contract=True) == {}


@pytest.mark.parametrize("key,period", [
    ("ttm_eps", "TTM"), ("latest_reported_eps", "LATEST_REPORTED_QUARTER"),
    ("latest_eps_estimate", "LATEST_REPORTED_QUARTER"),
    ("latest_eps_surprise_pct", "LATEST_REPORTED_QUARTER"),
])
def test_legacy_nasdaq_reported_eps_requires_fixed_provider_contract(tmp_path, key, period):
    source = "Nasdaq 公開摘要與 EPS（美股基本面備援）"
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {key: 5.0}, source=source)
        args = dict(ticker="META", metric_names=[key], before_or_on=DAY, period_contract=True)
        assert load_latest_valuation_metrics(conn, **args) == {}
        save(conn, {key: 5.0, **verified(**{key: period})}, source=source)
        assert load_latest_valuation_metrics(conn, **args) == {}
        save(conn, {key: 5.0, **verified(**{key: period}),
                    "reported_eps_periods": {key: "2026-09"}}, source=source)
        assert load_latest_valuation_metrics(conn, **args) == {key: (5., DAY, source, period)}


def test_copied_reported_eps_uses_original_source_for_legacy_rejection(tmp_path):
    metrics = {"ttm_eps": 5., "fundamentals_as_of_dates": {"ttm_eps": "2026-11-01"},
               "fundamentals_sources": {"ttm_eps": "Nasdaq EPS"}}
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, metrics, source=PRICE_SOURCE)
        args = dict(ticker="META", metric_names=["ttm_eps"], before_or_on=DAY,
                    included_sources=[PRICE_SOURCE], period_contract=True)
        assert load_latest_provenanced_valuation_metrics(conn, **args) == {}
        save(conn, {**metrics, **verified(ttm_eps="TTM"),
                    "reported_eps_periods": {"ttm_eps": "2026-09"}}, source=PRICE_SOURCE)
        assert load_latest_provenanced_valuation_metrics(conn, **args) == {
            "ttm_eps": (5., date(2026,11,1), "Nasdaq EPS", "TTM")}


@pytest.mark.parametrize("quarter", ["2024-09", "2026-12", "2026-9", None])
def test_reported_cache_rejects_stale_future_or_malformed_quarter_proof(tmp_path, quarter):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"ttm_eps": 5., **verified(ttm_eps="TTM"),
                    "reported_eps_periods": {"ttm_eps": quarter}}, source="Nasdaq EPS")
        assert load_latest_valuation_metrics(conn, "META", metric_names=["ttm_eps"],
            before_or_on=DAY, period_contract=True) == {}


def test_same_day_reported_value_cannot_inherit_or_borrow_quarter_evidence(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        proof = {**verified(ttm_eps="TTM", latest_reported_eps="LATEST_REPORTED_QUARTER"),
                 "reported_eps_periods": {"ttm_eps": "2026-09", "latest_reported_eps": "2026-09"}}
        save(conn, {"ttm_eps": 5., "latest_reported_eps": 2., **proof}, source="Nasdaq EPS")
        save(conn, {"ttm_eps": 999., **verified(ttm_eps="TTM")}, source="Nasdaq EPS")
        save(conn, proof, source="Nasdaq EPS")  # metadata alone cannot certify 999
        result = load_latest_valuation_metrics(conn, "META", metric_names=["ttm_eps", "latest_reported_eps"],
                                              before_or_on=DAY, period_contract=True)
        assert result == {"latest_reported_eps": (2., DAY, "Nasdaq EPS", "LATEST_REPORTED_QUARTER")}


def test_newer_fundamental_observation_keeps_separate_price_and_knowledge_dates(tmp_path):
    from stock_daily_research.runner import _merge_dated_fundamental_values
    price_at = datetime(2026, 11, 5, 21, tzinfo=timezone.utc)
    observed_at = datetime(2026, 11, 6, 14, tzinfo=timezone.utc)
    price = ValuationSnapshot("META", DAY, PRICE_SOURCE, {"last_close": 130.}, price_at)
    merged, _ = _merge_dated_fundamental_values(price, {"ttm_eps": (5., observed_at.date(), "Nasdaq EPS")},
        metric_periods={"ttm_eps": "TTM"}, reported_eps_periods={"ttm_eps": "2026-09"}, observed_at=observed_at)
    with init_db(tmp_path/"db.sqlite3") as conn:
        save_valuation(conn, merged)
        args = dict(ticker="META", metric_names=["ttm_eps"], included_sources=[PRICE_SOURCE], period_contract=True)
        assert load_latest_provenanced_valuation_metrics(conn, **args, before_or_on=DAY) == {}
        assert load_latest_provenanced_valuation_metrics(conn, **args, before_or_on=observed_at.date(),
            known_at=observed_at.replace(hour=13)) == {}
        proof = {}
        assert load_latest_provenanced_valuation_metrics(conn, **args, before_or_on=observed_at.date(),
            known_at=observed_at, period_evidence=proof) == {"ttm_eps": (5., observed_at.date(), "Nasdaq EPS", "TTM")}
        assert proof == {"ttm_eps": "2026-09"}
        assert load_latest_valuation_snapshot(conn, "META", before_or_on=observed_at.date()).retrieved_at == price_at


def test_historical_rebuild_does_not_erase_later_known_value_on_same_price_day(tmp_path, monkeypatch):
    from stock_daily_research import runner
    from stock_daily_research.runner import _merge_dated_fundamental_values
    price_at = datetime(2026, 11, 5, 21, tzinfo=timezone.utc)
    observed_at = datetime(2026, 11, 6, 14, tzinfo=timezone.utc)
    price = ValuationSnapshot("META", DAY, PRICE_SOURCE, {"last_close": 130.}, price_at)
    merged, _ = _merge_dated_fundamental_values(price, {"ttm_eps": (5., observed_at.date(), "Nasdaq EPS")},
        metric_periods={"ttm_eps": "TTM"}, reported_eps_periods={"ttm_eps": "2026-09"}, observed_at=observed_at)
    database = tmp_path/"db.sqlite3"
    with init_db(database) as conn:
        save_valuation(conn, merged)
    config = tmp_path/"watchlist.yaml"
    config.write_text("settings:\n  report_timezone: UTC\ntickers:\n  - symbol: META\n    company_name: Meta\n")
    monkeypatch.setattr(runner, "get_or_create_local_api_token", lambda: "fixture")
    replay = runner.run_daily(config_path=config, db_path=database, output_dir=tmp_path/"reports",
                              report_date=DAY, offline=True, fetch_news=False, fetch_macro=False,
                              fetch_taiwan_data=False, progress=False)
    assert replay.ticker_reports[0].valuation.metrics["last_close"] == 130.
    assert replay.ticker_reports[0].valuation.metrics.get("ttm_eps") is None
    with init_db(database) as conn:
        cached = load_latest_valuation_snapshot(conn, "META", before_or_on=observed_at.date())
        assert cached.metrics["ttm_eps"] == 5.
        assert cached.metrics["reported_eps_periods"]["ttm_eps"] == "2026-09"


def test_native_non_estimate_values_remain_available_with_null_period(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"ttm_eps": 5., "market_cap": 1000.})
        result = load_latest_valuation_metrics(conn, "META", metric_names=["ttm_eps", "market_cap"],
                                               before_or_on=DAY, period_contract=True)
        assert result == {"ttm_eps": (5., DAY, "yfinance", None),
                          "market_cap": (1000., DAY, "yfinance", None)}


@pytest.mark.parametrize("fresh", [
    {"forward_eps": 20.},
    {"forward_eps": 20., "period_schema_version": 2, "metric_periods": {"forward_eps": "NTM"}},
    {"forward_eps": 20., "period_schema_version": 1, "metric_periods": "invalid"},
    {"forward_eps": 20., "period_schema_version": True, "metric_periods": {"forward_eps": "NTM"}},
])
def test_same_day_native_refresh_loses_old_period_but_preserves_untouched_fields(tmp_path, fresh):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"forward_eps": 10., "next_fy_eps": 30.,
                    **verified(forward_eps="NTM", next_fy_eps="NEXT_FY")})
        save(conn, fresh)
        snapshot = load_latest_valuation_snapshot(conn, "META", before_or_on=DAY)
        assert snapshot.metrics["forward_eps"] == 20.
        assert snapshot.metrics["metric_periods"] == {"next_fy_eps": "NEXT_FY"}
        assert snapshot.metrics["period_schema_version"] == 1
        result = load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps", "next_fy_eps"],
                                               before_or_on=DAY, period_contract=True)
        assert result == {"next_fy_eps": (30., DAY, "yfinance", "NEXT_FY")}


def test_partial_native_refresh_retains_periods_for_unwritten_values(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"forward_eps": 0., **verified(forward_eps="NTM")})
        save(conn, {"market_cap": 1000.})
        result = load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"],
                                               before_or_on=DAY, period_contract=True)
        assert result == {"forward_eps": (0., DAY, "yfinance", "NTM")}


def test_period_only_same_day_update_cannot_bless_old_unknown_value(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"forward_eps": 999.})
        save(conn, verified(forward_eps="NTM"))
        assert load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"],
                                             before_or_on=DAY, period_contract=True) == {}


def test_updated_forecast_cannot_inherit_old_absolute_period_end(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"next_q_revenue": 50., **verified(next_q_revenue="NEXT_QUARTER"),
                    "metric_period_ends": {"next_q_revenue": "2026-12-31"}})
        save(conn, {"next_q_revenue": 55., **verified(next_q_revenue="NEXT_QUARTER")})
        snapshot = load_latest_valuation_snapshot(conn, "META", before_or_on=DAY)
        assert snapshot.metrics["metric_period_ends"] == {}
        # Metadata alone cannot certify the already stored value either.
        save(conn, {**verified(next_q_revenue="NEXT_QUARTER"),
                    "metric_period_ends": {"next_q_revenue": "2027-03-31"}})
        snapshot = load_latest_valuation_snapshot(conn, "META", before_or_on=DAY)
        assert snapshot.metrics["metric_period_ends"] == {}


def test_price_only_source_exclusion_is_preserved(tmp_path):
    with init_db(tmp_path/"db.sqlite3") as conn:
        save(conn, {"forward_eps": 10., **verified(forward_eps="NTM")}, source=PRICE_SOURCE)
        assert load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"], before_or_on=DAY,
            excluded_sources=[PRICE_SOURCE], period_contract=True) == {}
