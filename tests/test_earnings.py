from dataclasses import replace
from datetime import date, datetime, timezone

from stock_daily_research.earnings import latest_schedule, schedule_is_fresh
from stock_daily_research.models import EarningsDate, TickerConfig, TickerReport
from stock_daily_research.report import earnings_display, render_html_report


def event(when=date(2026, 10, 29), source="yfinance", retrieved=date(2026, 10, 28)):
    return EarningsDate("META", "Meta", when, "after_market", None, None, None, None,
                        source, datetime.combine(retrieved, datetime.min.time(), timezone.utc))


def test_a_new_fetch_of_old_forecast_cannot_override_a_scheduled_correction():
    scheduled = event(date(2026, 10, 21), "Nasdaq/Zacks 公開財報日曆（已排程）", date(2026, 10, 21))
    assert latest_schedule([scheduled, event()]) == scheduled


def test_next_quarter_can_replace_previous_quarters_official_schedule():
    previous = event(date(2026, 7, 29), "Nasdaq/Zacks 公開財報日曆（已排程）", date(2026, 7, 20))
    upcoming = event()
    assert latest_schedule([previous, upcoming]) == upcoming


def test_old_forecast_expires_even_if_its_event_date_is_still_upcoming():
    old = event(retrieved=date(2026, 8, 24))
    assert not schedule_is_fresh(old, date(2026, 10, 29))


def test_earnings_display_distinguishes_us_day_and_taipei_next_morning():
    item = TickerReport(TickerConfig("META", "Meta"), [], [], None,
                        event(source="Nasdaq/Zacks 公開財報日曆（已排程）"))
    display = earnings_display(item, date(2026, 10, 29))
    assert display["label"] == "10/29 美東盤後"
    assert "台北 10/30 清晨" in display["detail"]
    assert "今日" not in display["label"]
    assert "來源擷取" in display["title"]
    past = earnings_display(replace(item, earnings=event(date(2026, 10, 21))), date(2026, 10, 29))
    assert "日期已過" in past["detail"]
    assert "今日" not in past["label"]


def test_live_past_revision_is_persisted_and_cannot_revive_forecast(tmp_path):
    from stock_daily_research.runner import _apply_earnings_fallbacks
    from stock_daily_research.storage import init_db, save_earnings
    ticker = TickerConfig("META", "Meta")
    scheduled = event(date(2026, 10, 21), "Nasdaq/Zacks 公開財報日曆（已排程）", date(2026, 10, 28))
    item = TickerReport(ticker, [], [], None, scheduled)
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_earnings(conn, event())
        first = _apply_earnings_fallbacks(conn, [item], date(2026, 10, 29))[0]
        offline = _apply_earnings_fallbacks(conn, [replace(item, earnings=None)], date(2026, 10, 29))[0]
    assert first.earnings is None
    assert offline.earnings is None
    assert any("2026-10-21" in warning for warning in offline.warnings)


def test_snapshot_html_does_not_reclassify_past_days_as_today():
    from stock_daily_research.models import DailyReport
    item = TickerReport(TickerConfig("META", "Meta"), [], [], None, event(date(2026, 10, 21)))
    report = DailyReport(date(2026, 10, 29), datetime(2026, 10, 29, tzinfo=timezone.utc), [item])
    html = render_html_report(report)
    assert "10/21 美東盤後" in html
    assert 'days <= 0 ? "今日財報' not in html
    assert "日期已過・結果待核實" in html
