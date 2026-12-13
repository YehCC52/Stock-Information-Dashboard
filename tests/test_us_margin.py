from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from stock_daily_research.models import DailyReport, TickerConfig, TickerReport, USMarginMonth
from stock_daily_research.report import render_html_report, render_markdown_report, us_margin_view
from stock_daily_research.storage import init_db, load_us_margin, save_us_margin
from stock_daily_research.us_margin import FinraMarginProvider, parse_finra_margin

AT = datetime(2026, 11, 5, 8, tzinfo=timezone.utc)
HTML = (Path(__file__).parent / "fixtures" / "finra_margin.html").read_text(encoding="utf-8")


def snapshot():
    return parse_finra_margin(HTML, report_date=date(2026, 11, 5), retrieved_at=AT)


def report(*, market="us", margin=True, when=date(2026, 11, 5)):
    symbol = "NVDA" if market == "us" else "2330.TW" if market == "twse" else "BTC-USD"
    item = TickerReport(TickerConfig(symbol, symbol, market=market), [], [], None, None)
    return DailyReport(when, AT, [item], us_margin=snapshot() if margin else None)


def test_recorded_official_balances_units_and_exact_changes():
    data = snapshot()
    assert data.months[-1].month == date(2026, 9, 1)
    assert data.months[-1].debit_million_usd == 1480054
    assert data.months[-1].margin_credit_million_usd == 218581
    view = us_margin_view(report())
    assert view["debt_label"] == "1.480 兆美元"
    assert view["mom_label"] == "+1.80%"
    assert view["three_month_label"] == "-1.47%"
    assert view["yoy_label"] == "N/A"
    assert view["has_yoy"] is False
    assert view["month_label"] == "2026-09"
    assert view["stale"] is False
    assert "月資料" in view["source_label"]


def test_missing_month_is_not_replaced_with_nearest_month_or_zero():
    data = snapshot()
    no_august = replace(data, months=tuple(row for row in data.months if row.month.month != 8))
    view = us_margin_view(replace(report(), us_margin=no_august))
    assert view["mom_label"] == "N/A"
    assert view["three_month_label"] == "-1.47%"


def test_future_months_do_not_enter_a_historical_snapshot():
    data = parse_finra_margin(HTML, report_date=date(2026, 8, 15), retrieved_at=AT)
    assert data.months[-1].month == date(2026, 7, 1)


@pytest.mark.parametrize("bad", ["N/A", "--", "NaN", "inf", "-1"])
def test_invalid_latest_balance_does_not_become_zero(bad):
    data = parse_finra_margin(HTML.replace("1,480,054", bad), report_date=date(2026, 11, 5), retrieved_at=AT)
    assert data.months[-1].month == date(2026, 8, 1)


def test_conflicting_months_are_rejected():
    duplicate = "<tr><td>Sep-26</td><td>1</td><td>2</td><td>3</td></tr>"
    with pytest.raises(ValueError, match="conflicting"):
        parse_finra_margin(HTML.replace("</tbody>", duplicate + "</tbody>"), report_date=date(2026, 11, 5), retrieved_at=AT)


def test_snapshot_cache_preserves_dates_and_knowledge_cutoff(tmp_path):
    first = snapshot()
    later = replace(first, retrieved_at=AT + timedelta(days=1))
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_us_margin(conn, first)
        save_us_margin(conn, first)
        save_us_margin(conn, later)
        assert conn.execute("SELECT COUNT(*) FROM us_margin_snapshots").fetchone()[0] == 2
        assert load_us_margin(conn, report_date=date(2026, 11, 5), known_at=AT) == first
        assert load_us_margin(conn, report_date=date(2026, 11, 4), known_at=AT-timedelta(days=1)) is None


@pytest.mark.parametrize("market,visible", [("us", True), ("twse", False), ("crypto", False)])
def test_us_risk_is_visible_only_in_its_own_market(market, visible):
    item = report(market=market)
    assert us_margin_view(item)["visible"] is visible
    html = render_html_report(item)
    assert ('id="us-margin-context"' in html) is visible
    if visible:
        assert 'data-market-context="us" hidden' in html
        assert "1.480 兆美元" in html
        assert "資料月 2026-09（月資料）" in html
        assert "## 美股市場槓桿" in render_markdown_report(item)


def test_missing_and_stale_data_are_explicit():
    assert us_margin_view(report(margin=False))["available"] is False
    old = us_margin_view(report(when=date(2027, 1, 1)))
    assert old["status"] == "月資料偏舊"
    assert old["debt_label"] == "1.480 兆美元"


def test_year_change_uses_exact_prior_year_month_when_available():
    data = replace(snapshot(), months=(USMarginMonth(date(2025, 9, 1), 100),
                                      USMarginMonth(date(2026, 9, 1), 120)))
    view = us_margin_view(replace(report(), us_margin=data))
    assert view["has_yoy"] is True
    assert view["yoy_label"] == "+20.00%"
    assert view["mom_label"] == "N/A"
    assert "年增 +20.00%" in render_html_report(replace(report(), us_margin=data))


def test_zero_is_preserved_and_zero_denominator_is_unavailable():
    data = replace(snapshot(), months=(USMarginMonth(date(2026, 8, 1), 0),
                                      USMarginMonth(date(2026, 9, 1), 0, 0, 0)))
    view = us_margin_view(replace(report(), us_margin=data))
    assert view["available"] is True
    assert view["debt_label"] == "0.000 兆美元"
    assert view["mom_label"] == "N/A"
    assert view["margin_credit_label"] == "0.0 十億美元"


@pytest.mark.parametrize("status,calls", [(403, 1), (404, 1), (429, 2), (500, 2)])
def test_only_transient_http_failures_are_retried(monkeypatch, status, calls):
    count = []
    def get(*a, **kw):
        count.append(kw)
        response = requests.Response()
        response.status_code = status
        response.url = "https://www.finra.org/"
        response.raise_for_status()
    monkeypatch.setattr("stock_daily_research.us_margin.requests.get", get)
    monkeypatch.setattr("stock_daily_research.us_margin.time.sleep", lambda *_a: None)
    with pytest.raises(requests.HTTPError):
        FinraMarginProvider().fetch(date(2026, 11, 5))
    assert len(count) == calls
    assert all(call["timeout"] == 10 for call in count)


def test_live_provider_cache_outage_and_disable_through_runner(tmp_path, monkeypatch):
    import stock_daily_research.runner as runner
    from stock_daily_research.models import ValuationSnapshot
    from stock_daily_research.storage import save_valuation
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz) if tz else AT.replace(tzinfo=None)
    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_history_available", lambda: False)
    monkeypatch.setattr(runner, "get_or_create_local_api_token", lambda: "test")
    config = tmp_path / "watch.yaml"
    config.write_text('tickers:\n  - symbol: NVDA\n    company_name: NVIDIA\n', encoding="utf-8")
    db = tmp_path / "db.sqlite3"
    with init_db(db) as conn:
        save_valuation(conn, ValuationSnapshot("NVDA", date(2026, 11, 5), "test", {"last_close": 100, "rsi_14": 50}, AT))
        conn.commit()
    requests_made = []
    def fetch(_self, when):
        requests_made.append(when)
        return snapshot()
    monkeypatch.setattr(runner.FinraMarginProvider, "fetch", fetch)
    args = dict(config_path=config, db_path=db, output_dir=tmp_path / "reports", fetch_news=False,
                fetch_macro=False, fetch_taiwan_data=False, progress=False)
    online = runner.run_daily(**args)
    assert online.us_margin == snapshot()
    assert len(requests_made) == 1
    runner.run_daily(**args)  # fresh cache must avoid another HTTP request
    assert len(requests_made) == 1
    assert runner.run_daily(**args, offline=True).us_margin == snapshot()
    assert runner.run_daily(**args, fetch_us_margin=False).us_margin is None
    assert len(requests_made) == 1
    stale = replace(snapshot(), retrieved_at=AT-timedelta(days=2))
    with init_db(db) as conn:
        conn.execute("DELETE FROM us_margin_snapshots")
        save_us_margin(conn, stale)
        conn.commit()
    def fail(*args):
        raise requests.Timeout("controlled outage")
    monkeypatch.setattr(runner.FinraMarginProvider, "fetch", fail)
    fallback = runner.run_daily(**args)
    assert fallback.us_margin == stale
    assert any("FINRA 美股槓桿統計暫時無法更新" in warning for warning in fallback.warnings)
    config.write_text('tickers:\n  - symbol: "2330.TW"\n    company_name: TSMC\n    market: twse\n', encoding="utf-8")
    calls_without_us = []
    def forbidden(*args):
        calls_without_us.append(True)
        raise AssertionError("Taiwan-only reports must not call FINRA")
    monkeypatch.setattr(runner.FinraMarginProvider, "fetch", forbidden)
    tw_only = runner.run_daily(**args)
    assert tw_only.us_margin is None
    assert calls_without_us == []
