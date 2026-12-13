"""Replay frozen evidence through the real offline runner, SQLite and templates.

Expected values are authored in JSON or literal safety cases, never calculated
with production date or display helpers. The manifest drives browser checks.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import yaml

import stock_daily_research.runner as runner
from stock_daily_research.models import (
    AppSettings, DailyReport, EarningsDate, MarketContext, PortfolioSettings,
    PositionConfig, TickerConfig, TickerReport, ValuationSnapshot, TickerResearchState,
)
from stock_daily_research.report import render_html_report
from stock_daily_research.storage import init_db, save_earnings, save_valuation, save_us_margin, upsert_ticker_research_state
from stock_daily_research.us_margin import parse_finra_margin

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "earnings_acceptance.json"


def scenarios():
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    resolved = {}
    for case in fixture["cases"]:
        expected = dict(resolved.get(case.get("copy_expected"), {}))
        expected.update(case.get("expected", {}))
        expected.update(case.get("overrides", {}))
        resolved[case["id"]] = expected
        yield fixture, {**case, "expected": expected}


def replay_case(root: Path, fixture: dict, case: dict, *, reverse_insert=False):
    root.mkdir(parents=True, exist_ok=True)
    at = datetime.fromisoformat(case["at"])
    report_date = at.date()
    tickers = fixture["tickers"]
    config_path = root / "watchlist.yaml"
    config_path.write_text(yaml.safe_dump({
        "settings": {"report_timezone": "Asia/Taipei"},
        "tickers": [{k: v for k, v in {**t, "company_name": t["symbol"]}.items() if k != "price"} for t in tickers],
    }), encoding="utf-8")
    database = root / "test.sqlite3"
    with init_db(database) as conn:
        upsert_ticker_research_state(conn, TickerResearchState(
            ticker="AAPL", checklist=["news"], review_status="in-progress",
            last_reviewed_at=at-timedelta(days=2),
        ))
        margin_html = (FIXTURE_PATH.parent / "finra_margin.html").read_text(encoding="utf-8")
        save_us_margin(conn, parse_finra_margin(margin_html, report_date=report_date, retrieved_at=at-timedelta(hours=1)))
        observations = list(fixture["observations"])
        if reverse_insert:
            observations.reverse()
        for symbol, when, session, source, retrieved in observations:
            source_url = fixture["evidence"].get(symbol)
            if source.startswith("公司IR") and source_url:
                source += " " + source_url
            save_earnings(conn, EarningsDate(symbol, symbol, date.fromisoformat(when), session,
                                            None, None, None, None, source, datetime.fromisoformat(retrieved)))
        for ticker in tickers:
            # Synthetic prices are still dated before any unfinished session;
            # this fixture verifies calendars, not live candle completion.
            price_date = report_date-timedelta(days=4)
            save_valuation(conn, ValuationSnapshot(
                ticker["symbol"], price_date, "Synthetic acceptance prices (not market data)",
                {"last_close": ticker["price"], "previous_close": ticker["price"],
                 "rsi_14": 50.0, "price_history_as_of_date": price_date.isoformat()}, at,
            ))
        conn.commit()

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz is not None else at.replace(tzinfo=None)

    with (
        patch.object(runner, "datetime", FrozenDateTime),
        patch.object(runner, "get_or_create_local_api_token", return_value="acceptance-only"),
        patch("requests.sessions.Session.request", side_effect=AssertionError("offline replay attempted network")),
    ):
        report = runner.run_daily(
            config_path=config_path, report_date=report_date, output_dir=root / "reports",
            db_path=database, offline=True, strict_integrity=True,
            fetch_news=False, fetch_macro=False, fetch_taiwan_data=False, progress=False,
        )
    html_path = root / "reports" / str(report_date.year) / f"{report_date.month:02d}" / f"{report_date}.html"
    expected_rows = {}
    for ticker in tickers:
        symbol = ticker["symbol"]
        active, label, detail, delta = case["expected"][symbol]
        expected_rows[symbol] = {
            "source_date": active, "label": label, "detail": detail, "delta": delta,
            "price": f"{ticker['price']:.2f}", "market": ticker["market"],
        }
    return report, {"id": case["id"], "at": case["at"], "html": str(html_path.resolve()),
                    "rows": expected_rows, "us_margin": fixture["us_margin_expectation"]}


def period_safety_case(root: Path):
    """Literal expectations, independent of production normalization/formatters.

    MSTR's recorded four reported quarters sum to -60.88 and the next four
    estimates sum to 60.81. Those quarters cross fiscal years: they are NTM,
    not an annual estimate. Synthetic rows exercise the other contract paths.
    """
    root.mkdir(parents=True, exist_ok=True)
    at = datetime.fromisoformat("2026-11-06T09:00:00+08:00")
    day = date(2026, 11, 5)
    common = {
        "last_close": 100., "previous_close": 99., "sma_20": 98., "sma_60": 95., "sma_120": 90.,
        "rsi_14": 55., "market_cap": 100_000_000_000., "volume_vs_20d": 1.5,
        "return_20d": 15., "return_60d": 25., "return_120d": 35.,
        "atr_contraction_ratio": .7, "bb_width_20_percentile": 15., "volume_5d_vs_20d": .7,
        "breakout_days_ago": 1., "breakout_pivot": 99., "breakout_hold_pct": 1.,
        "breakout_volume_vs_20d": 1.5, "prior_20d_high": 99., "prior_20d_low": 97.,
        "atr_20": 1., "avg_dollar_volume_20d": 100_000_000.,
        "price_history_as_of_date": "2026-11-05", "technical_history_version": 4,
        "chart_dates_60": sorted((day-timedelta(days=i)).isoformat() for i in range(60)),
        "chart_close_60": [80+i/3 for i in range(59)]+[100.],
        "fifty_two_week_high": 108.,
    }
    inputs = {
        "MSTR": {"last_close": 129.30, "ttm_eps": -60.88, "forward_eps": 60.81,
                 "period_schema_version": 1, "metric_periods": {"ttm_eps": "TTM", "forward_eps": "NTM"},
                 "reported_eps_periods": {"ttm_eps": "2026-09"}, "reported_eps_observed_on": "2026-11-05"},
        "ANNUAL": {"ttm_eps": 5., "next_fy_eps": 6., "period_schema_version": 1,
                   "metric_periods": {"next_fy_eps": "NEXT_FY"}},
        "LEGACY": {"ttm_eps": 5., "trailing_pe": 20., "forward_eps": 999.,
                   "next_fy_eps": 999., "forward_pe": .1, "eps_growth_pct": 9999.,
                   "price_history_as_of_date": "2026-11-04"},
    }
    rows = []
    for symbol, extra in inputs.items():
        ticker = TickerConfig(symbol, symbol, position=PositionConfig(status="watchlist"))
        metrics = {**common, **extra}
        # The price date and OHLC evidence must agree even for the stale row;
        # it is rejected because it is stale, not because of contradictory data.
        if symbol == "LEGACY":
            metrics["chart_dates_60"] = sorted((day-timedelta(days=i+1)).isoformat() for i in range(60))
        if symbol == "MSTR":
            metrics["chart_close_60"] = common["chart_close_60"][:-1] + [129.30]
        rows.append(TickerReport(ticker, [], [], ValuationSnapshot(symbol, day,
                    "Recorded Nasdaq EPS / controlled prices" if symbol == "MSTR" else "controlled acceptance fixture",
                    metrics, at), None))
    report = DailyReport(at.date(), at, rows,
        market_context=MarketContext(benchmark_returns={"spy_20d": 2., "qqq_20d": 3., "spy_60d": 5.,
                        "qqq_60d": 6., "spy_120d": 8., "qqq_120d": 9.}),
        settings=AppSettings(portfolio=PortfolioSettings(risk_budget_by_currency={"USD": 1000.})),
        research_states={symbol: TickerResearchState(symbol, thesis_state="active", entry_plan="99-101", add_zone="99-101")
                         for symbol in inputs})
    path = root / "period-safety.html"
    path.write_text(render_html_report(report), encoding="utf-8")
    return {"id": "estimate-period-and-price-gate", "at": at.isoformat(), "html": str(path.resolve()), "rows": {
        "MSTR": {"eps": "TTM -60.88／NTM 60.81", "signal": "TTM 虧損", "pe": "2.13 NTM",
                 "forbidden": ["下一財年", "預估轉盈"]},
        "ANNUAL": {"eps": "TTM 5.00／下一財年 6.00", "pe": "16.67 下一財年"},
        "LEGACY": {"eps": "TTM 5.00", "pe": "20.00 TTM", "blocked": True,
                   "old_session": "2026-11-04", "expected_session": "2026-11-05", "old_close": "100.00",
                   "forbidden": ["999", "9999", "預估轉盈"]},
    }}


def sma10_safety_case(root: Path):
    """Literal synthetic 10MA values for market/mobile browser acceptance."""
    root.mkdir(parents=True, exist_ok=True)
    at = datetime.fromisoformat("2026-12-04T08:00:00+08:00")
    day = date(2026, 12, 3)
    symbols = ["MU", "NVDA", "TSM", "GOOGL", "MRVL", "AVGO", "PLTR", "SPCX",
               "AMD", "MSTR", "AAOI", "LITE", "COHR", "CRWD", "TSLA"]
    tickers = [TickerConfig(symbol, symbol, position=PositionConfig(status="holding")) for symbol in symbols]
    tickers += [TickerConfig("2330.TW", "台積電", market="twse", currency="TWD"),
                TickerConfig("BTC-USD", "Bitcoin", market="crypto", has_fundamentals=False)]
    items = []
    for ticker in tickers:
        price = 98.0 if ticker.symbol == "GOOGL" else 100.0
        metrics = {"last_close": price, "previous_close": price, "sma_10": 100.0,
                   "sma_20": 95.0, "sma_60": 90.0, "sma_120": 80.0,
                   "rsi_14": 50.0, "price_basis": "completed_daily_close",
                   "price_history_as_of_date": day.isoformat(), "technical_history_version": 4}
        if ticker.symbol == "GOOGL":
            metrics["volume_vs_20d"] = 2.0
        items.append(TickerReport(ticker, [], [], ValuationSnapshot(ticker.symbol, day,
                                  "Synthetic acceptance only", metrics, at), None))
    rows = []
    for symbol in symbols:
        if symbol == "TSLA":
            rows.append({"symbol": symbol, "quality": "SOURCE_CONFLICT", "signal": "SIGNAL_UNAVAILABLE",
                         "reason": "雙來源 10MA 相差 1.00%，價格口徑待核對，暫停減碼參考",
                         "as_of_date": day.isoformat(), "close": 100.0, "comparison_basis_review": True,
                         "comparison_sma10": [{"source": "yahoo", "basis": "SPLIT_ADJUSTED", "average": 100.0},
                                              {"source": "nasdaq", "basis": "UNKNOWN", "average": 99.0}]})
        else:
            is_reduce = symbol == "GOOGL"
            rows.append({"symbol": symbol, "quality": "VERIFIED", "as_of_date": day.isoformat(),
                         "close": 98.0 if is_reduce else 100.0, "sma10": 100.0,
                         "deviation_pct": -2.0 if is_reduce else 0.0, "near_ma": True,
                         "signal": "REDUCE_CANDIDATE" if is_reduce else "ABOVE_OR_ON",
                         "reason": "連續兩個交易日收盤跌破 10MA，可評估持倉風險" if is_reduce else "未觸發 10MA 減碼參考"})
    report = DailyReport(at.date(), at, items, settings=AppSettings(), sma10_monitor={
        "status": "DEGRADED", "report_date": at.date().isoformat(), "target_date": day.isoformat(),
        "requested_count": 15, "verified_count": 14,
        "priority_symbols": ["GOOGL", "CRWD", "PLTR", "TSLA", "SPCX"], "rows": rows,
    })
    path = root / "sma10-safety.html"
    path.write_text(render_html_report(report), encoding="utf-8")
    return {"id": "sma10-separate-entry-and-reduction", "at": at.isoformat(), "html": str(path.resolve()),
            "priority_count": 5, "monitor_count": 15}


def generate_browser_manifest(output: Path) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    cases = []
    for fixture, case in scenarios():
        _, manifest = replay_case(output / case["id"], fixture, case)
        cases.append(manifest)
    path = output / "manifest.json"
    safety_cases = [period_safety_case(output / "period-safety")]
    sma10_case = sma10_safety_case(output / "sma10-safety")
    path.write_text(json.dumps({"cases": cases, "safety_cases": safety_cases, "sma10_case": sma10_case}, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
