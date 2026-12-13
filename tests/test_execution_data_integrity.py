from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from stock_daily_research.market_sessions import execution_price_integrity, latest_completed_session_day
from stock_daily_research.models import (
    AppSettings, DailyReport, InvestmentPlan, MarketContext, PortfolioSettings,
    PositionConfig, TickerConfig, TickerReport, TickerResearchState, ValuationSnapshot,
)
from stock_daily_research.report import (
    capital_allocation_queue, morning_actions, plan_triggers, render_html_report, right_side_execution_plan,
    strategy_screener, ticker_insights, todays_focus,
)


AT = datetime.fromisoformat("2026-11-06T09:00:00+08:00")


def candidate(market="us", price_day="2026-11-05", symbol="TEST"):
    day = date.fromisoformat(price_day)
    dates = sorted((day-timedelta(days=i)).isoformat() for i in range(60))
    metrics = {
        "last_close": 100., "previous_close": 99., "sma_20": 98., "sma_60": 95., "sma_120": 90.,
        "rsi_14": 55., "market_cap": 100_000_000_000., "volume_vs_20d": 1.5,
        "return_20d": 15., "return_60d": 25., "return_120d": 35.,
        "atr_contraction_ratio": .7, "bb_width_20_percentile": 15., "volume_5d_vs_20d": .7,
        "breakout_days_ago": 1., "breakout_pivot": 99., "breakout_hold_pct": 1.,
        "breakout_volume_vs_20d": 1.5, "prior_20d_high": 99., "prior_20d_low": 97.,
        "atr_20": 1., "avg_dollar_volume_20d": 100_000_000.,
        "price_history_as_of_date": price_day, "technical_history_version": 4,
        "chart_dates_60": dates, "chart_close_60": [80+i/3 for i in range(59)]+[100.],
        "fifty_two_week_high": 108.,
    }
    ticker = TickerConfig(symbol, symbol, market=market, currency="TWD" if market in {"twse", "tpex"} else "USD",
                          has_fundamentals=market != "crypto", position=PositionConfig(status="watchlist"))
    return TickerReport(ticker, [], [], ValuationSnapshot(symbol, day, "controlled fixture", metrics, AT), None)


def report(item, *, at=AT, report_day=None):
    return DailyReport(report_day or at.date(), at, [item],
        market_context=MarketContext(benchmark_returns={
            "spy_20d": 2., "qqq_20d": 3., "spy_60d": 5., "qqq_60d": 6., "spy_120d": 8., "qqq_120d": 9.,
        }),
        settings=AppSettings(portfolio=PortfolioSettings(risk_budget_by_currency={item.ticker.currency: 1000.})),
        research_states={item.ticker.symbol: TickerResearchState(item.ticker.symbol, thesis_state="active", entry_plan="99-101", add_zone="99-101")})


@pytest.mark.parametrize("market,instant,expected", [
    ("us", "2026-11-06T04:59:00+08:00", "2026-11-04"),
    ("us", "2026-11-06T05:00:00+08:00", "2026-11-05"),
    ("us", "2026-07-11T04:00:00+08:00", "2026-07-10"),
    ("us", "2026-11-08T12:00:00+08:00", "2026-11-06"),
    ("us", "2026-12-12T04:59:00+08:00", "2026-12-10"),
    ("us", "2026-12-12T05:00:00+08:00", "2026-12-11"),
    ("us", "2026-11-27T01:00:00+08:00", "2026-11-25"),
    ("us", "2026-11-28T02:00:00+08:00", "2026-11-27"),
    ("twse", "2026-09-29T09:00:00+08:00", "2026-09-24"),
    ("tpex", "2026-11-08T12:00:00+08:00", "2026-11-06"),
    ("crypto", "2026-11-06T07:59:00+08:00", "2026-11-04"),
    ("crypto", "2026-11-06T08:00:00+08:00", "2026-11-05"),
])
def test_completed_sessions_use_market_timezone_weekends_and_holidays(market, instant, expected):
    assert latest_completed_session_day(market, datetime.fromisoformat(instant)) == date.fromisoformat(expected)


def test_verified_price_can_pass_execution_gate():
    item = candidate()
    plan = right_side_execution_plan(report(item), item)
    assert plan["status"] == "ready"
    assert plan["data_verified"] is True
    assert plan["max_units"] > 0
    assert next(g for g in plan["gates"] if g["key"] == "price_integrity")["passed"] is True


@pytest.mark.parametrize("problem", ["missing-date", "old-date", "future-bar", "unknown-completion",
                                      "open-bar", "cached-open-bar", "chart-mismatch", "infinite-price"])
def test_unverified_price_blocks_sizing_and_all_price_action_routes(problem):
    item = candidate()
    metrics = item.valuation.metrics
    if problem == "missing-date": metrics.pop("price_history_as_of_date")
    if problem == "old-date": metrics["price_history_as_of_date"] = "2026-11-04"
    if problem == "future-bar": metrics["price_history_as_of_date"] = "2026-11-06"
    if problem == "unknown-completion": metrics.pop("technical_history_version")
    if problem == "open-bar": metrics["price_history_complete"] = False
    if problem == "cached-open-bar": metrics["price_history_complete"] = "False"
    if problem == "chart-mismatch": metrics["chart_dates_60"][-1] = "2026-11-06"
    if problem == "infinite-price": metrics["last_close"] = float("inf")
    context = report(item)
    plan = right_side_execution_plan(context, item)
    if plan is not None:
        assert plan["status"] == "blocked"
        assert plan["data_verified"] is False
        assert plan["max_units"] is None
        assert plan["entry_reference"] is None
        assert plan["target_2r"] is None
    assert plan_triggers(context) == []
    assert todays_focus(context)["pullback_setup"] == []
    assert capital_allocation_queue(context)["A"] == []
    assert capital_allocation_queue(context)["B"] == []
    for strategy in strategy_screener(context)["strategies"]:
        if strategy["key"] in {"breakout", "pullback", "squeeze", "unusual", "fundamental"}:
            assert strategy["rows"] == []
    insights = ticker_insights(item, context.report_date, price_guard=execution_price_integrity(context, item))
    if insights["right_side"]:
        assert insights["right_side"]["actionable"] is False
        assert insights["right_side"]["status"] == "價格資料未確認"


def test_manual_thesis_review_survives_when_price_actions_are_blocked():
    item = candidate()
    item.valuation.metrics.pop("price_history_as_of_date")
    context = report(item)
    context.research_states[item.ticker.symbol] = replace(context.research_states[item.ticker.symbol], thesis_state="broken")
    actions = morning_actions(context)
    assert any(row["label"] == "Thesis" for row in actions)
    assert not any(row["label"] in {"Entry zone", "Add zone", "Stop nearby", "Demand confirmed"} for row in actions)


def test_weekend_report_labels_pending_close_at_dashboard_card_and_chart():
    at = datetime.fromisoformat("2026-12-12T08:00:00+08:00")
    stale = candidate(price_day="2026-12-10")
    html = render_html_report(report(stale, at=at))
    assert '應有交易日 2026-12-11' in html
    assert 'data-market-price-lag>仍有行情停在 2026-12-10' in html
    assert 'data-ticker-price-lag>收盤待更新' in html
    assert 'data-chart-price-lag>圖表使用歷史資料。請等 2026-12-11' in html
    card = html.split('id="ticker-test"', 1)[1].split('</article>', 1)[0]
    assert 'class="execution-plan-grid"' not in card

    fresh = candidate(price_day="2026-12-11")
    html = render_html_report(report(fresh, at=at))
    assert '產報時收盤行情已確認' in html
    for marker in ('data-market-price-lag', 'data-ticker-price-lag', 'data-chart-price-lag'):
        assert marker not in html


def test_historical_report_uses_its_own_knowledge_window():
    item = candidate(price_day="2026-11-04")
    context = report(item, at=datetime(2027,1,1,tzinfo=timezone.utc), report_day=date(2026,11,5))
    assert execution_price_integrity(context, item)["passed"] is True


def test_calendar_unknown_is_unavailable_not_ready(monkeypatch):
    # The user's verified 2027 cache can legitimately exist. This case must
    # control the unknown-calendar condition instead of depending on local files.
    import stock_daily_research.market_sessions as sessions
    monkeypatch.setattr(sessions, "cached_exchange_year", lambda *_args: None)
    item = candidate(market="twse", price_day="2027-01-04")
    context = report(item, at=datetime.fromisoformat("2027-01-04T15:00:00+08:00"))
    guard = execution_price_integrity(context, item)
    assert guard["passed"] is False
    assert "日曆" in guard["detail"]
