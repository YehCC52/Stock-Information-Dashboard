"""Cross-run and concurrent-write cases missed by single-snapshot tests."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from stock_daily_research.models import (
    DailyReport, EarningsDate, InvestmentPlan, PositionConfig, PostEarningsReview,
    ResearchDefaults, TickerConfig, TickerReport, TickerResearchState,
    TradeJournalEntry, ValuationSnapshot,
)
from stock_daily_research.runner import _apply_earnings_fallbacks, _apply_fundamental_fallbacks, _apply_plan_defaults
from stock_daily_research.storage import (
    export_research_state_payload, import_research_state_payload, init_db,
    load_latest_valuation_metrics, load_latest_valuation_snapshot,
    load_post_earnings_reviews, load_ticker_research_states, load_trade_journal_entries,
    save_report, save_valuation,
)
from stock_daily_research.report import earnings_delta, earnings_display, from_52w_high_pct

AT = datetime(2026, 11, 5, 1, tzinfo=timezone.utc)
TICKER = TickerConfig("META", "Meta")


def item(valuation=None, earnings=None):
    return TickerReport(TICKER, [], [], valuation, earnings)


def value(when, metrics, source="yfinance"):
    return ValuationSnapshot("META", when, source, metrics, AT)


def test_report_seed_cannot_overwrite_concurrent_api_edit(tmp_path):
    db = tmp_path / "db.sqlite3"
    seed = DailyReport(AT.date(), AT, [item()],
        research_states={"META": TickerResearchState("META", note="old", position=PositionConfig(shares=10))},
        post_earnings_reviews={"META": PostEarningsReview("META", conclusion="old")},
        trade_journal=[TradeJournalEntry("trade-1", "META", note="old")])
    with init_db(db) as writer:
        save_report(writer, seed)
    with init_db(db) as report_conn:
        stale = replace(seed, research_states=load_ticker_research_states(report_conn),
                        post_earnings_reviews=load_post_earnings_reviews(report_conn),
                        trade_journal=load_trade_journal_entries(report_conn))
        assert not report_conn.in_transaction
        with init_db(db) as api_conn:
            payload = export_research_state_payload(api_conn)
            payload["tickers"]["META"].update(note="new", position={"shares": 20})
            payload["tickers"]["META"]["post_earnings_review"]["conclusion"] = "new"
            payload["trades"][0]["note"] = "new"
            import_research_state_payload(api_conn, payload)
        save_report(report_conn, stale)
        assert load_ticker_research_states(report_conn)["META"].note == "new"
        assert load_ticker_research_states(report_conn)["META"].position.shares == 20
        assert load_post_earnings_reviews(report_conn)["META"].conclusion == "new"
        assert load_trade_journal_entries(report_conn)[0].note == "new"
        assert report_conn.execute("SELECT count(*) FROM ticker_notes_history").fetchone()[0] == 2


@pytest.mark.parametrize("source", ["yfinance", "Nasdaq 公開歷史日線（美股價格備援）"])
def test_repeated_price_only_updates_cannot_refresh_old_eps(tmp_path, source):
    first = date(2026, 1, 1)
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_valuation(conn, value(first, {"forward_eps": 10,
            "period_schema_version": 1, "metric_periods": {"forward_eps": "NTM"}}))
        for when in [date(2026, 1, 2), date(2026, 1, 22), date(2026, 2, 10), date(2026, 3, 1)]:
            result = _apply_fundamental_fallbacks(conn, [item(value(when, {"last_close": 100}, source))], when)[0]
            if when <= first + timedelta(days=21):
                assert result.valuation.metrics["forward_eps"] == 10
                assert result.valuation.metrics["fundamentals_as_of_dates"]["forward_eps"] == "2026-01-01"
            else:
                assert result.valuation.metrics.get("forward_eps") is None
            save_report(conn, DailyReport(when, AT, [result]))


def test_legacy_laundered_chain_and_nonempty_cache_expire(tmp_path):
    with init_db(tmp_path / "db.sqlite3") as conn:
        previous = date(2026, 1, 1)
        save_valuation(conn, value(previous, {"forward_eps": 10}))
        for when in [date(2026, 1, 2), date(2026, 1, 22), date(2026, 2, 10)]:
            save_valuation(conn, value(when, {
                "last_close": 100, "forward_eps": 10, "forward_pe": 10,
                "fundamentals_as_of_dates": {"forward_eps": previous.isoformat(), "forward_pe": previous.isoformat()},
                "fundamentals_sources": {"forward_eps": "yfinance", "forward_pe": "yfinance"},
            }))
            previous = when
        when = date(2026, 3, 1)
        assert load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"],
            before_or_on=when, after_or_on=when-timedelta(days=21)) == {}
        cached = load_latest_valuation_snapshot(conn, "META", before_or_on=when)
        result = _apply_fundamental_fallbacks(conn, [item(cached)], when)[0]
        assert result.valuation.metrics["forward_eps"] is None
        assert result.valuation.metrics["forward_pe"] is None


def test_same_day_native_refresh_removes_copied_provenance(tmp_path):
    when = AT.date()
    with init_db(tmp_path / "db.sqlite3") as conn:
        save_valuation(conn, value(when, {"forward_eps": 10,
            "fundamentals_as_of_dates": {"forward_eps": "2026-10-01"},
            "fundamentals_sources": {"forward_eps": "yfinance"}}))
        save_valuation(conn, value(when, {"forward_eps": 20}))
        fields = load_latest_valuation_metrics(conn, "META", metric_names=["forward_eps"], before_or_on=when)
        assert fields["forward_eps"] == (20, when, "yfinance")


def test_live_fetch_after_run_start_is_included_in_first_report(tmp_path, monkeypatch):
    import stock_daily_research.runner as runner
    class Clock(datetime):
        calls = 0
        @classmethod
        def now(cls, tz=None):
            cls.calls += 1
            when = AT if cls.calls == 1 else AT + timedelta(minutes=1)
            return when.astimezone(tz) if tz else when.replace(tzinfo=None)
    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(runner, "_yahoo_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_finance_available", lambda: False)
    monkeypatch.setattr(runner, "_nasdaq_history_available", lambda: False)
    monkeypatch.setattr(runner, "get_or_create_local_api_token", lambda: "test-token")
    live = EarningsDate("META", "Meta", date(2026, 11, 12), "after_market", None, None,
                        None, None, "Nasdaq/Zacks 公開財報日曆（已排程）", AT+timedelta(seconds=30))
    db = tmp_path/"db.sqlite3"
    def fetch(*args, **kwargs):
        # This edit occurs after run_daily loaded its initial research snapshot.
        with init_db(db) as api:
            import_research_state_payload(api, {"tickers": {"META": {"note": "edit during fetch", "position": {"shares": 20}}}})
        return [item(value(AT.date(), {"last_close": 100}), live)]
    monkeypatch.setattr(runner, "_fetch_all_tickers", fetch)
    config = tmp_path / "watch.yaml"
    config.write_text("tickers:\n  - symbol: META\n    company_name: Meta\n", encoding="utf-8")
    report = runner.run_daily(config, db_path=db, output_dir=tmp_path/"reports",
        fetch_news=False, fetch_macro=False, fetch_taiwan_data=False, fetch_us_margin=False, progress=False)
    assert report.generated_at == AT + timedelta(minutes=1)
    assert live.source_retrieved_at < report.generated_at
    assert report.ticker_reports[0].earnings == live
    assert report.research_states["META"].note == "edit during fetch"
    assert report.ticker_reports[0].ticker.position.shares == 20


@pytest.mark.parametrize("day", [date(2026, 3, 10), date(2026, 11, 5)])
def test_us_after_market_remains_active_in_next_taipei_day(tmp_path, day):
    from zoneinfo import ZoneInfo
    early = datetime.combine(day, datetime.min.time(), ZoneInfo("Asia/Taipei")) + timedelta(minutes=30)
    event = EarningsDate("META", "Meta", day-timedelta(days=1), "after_market", None, None,
                        None, None, "Nasdaq/Zacks 公開財報日曆（已排程）", early-timedelta(days=1))
    with init_db(tmp_path / "db.sqlite3") as conn:
        resolved = _apply_earnings_fallbacks(conn, [item(earnings=event)], day, known_at=early)[0]
        assert resolved.earnings == event
        assert earnings_delta(resolved, day) == 0
        assert "日期已過" not in earnings_display(resolved, day, early)["detail"]
        assert "台北" in earnings_display(resolved, day, early)["detail"]
        later = early.replace(hour=10)
        assert _apply_earnings_fallbacks(conn, [item()], day, known_at=later)[0].earnings is None
        assert _apply_earnings_fallbacks(conn, [item()], day+timedelta(days=1))[0].earnings is None
        for market in ("twse", "tpex"):
            local = replace(item(earnings=event), ticker=replace(TICKER, market=market))
            assert _apply_earnings_fallbacks(conn, [local], day)[0].earnings is None


def test_nasdaq_52_week_extremes_exclude_older_and_future_rows(monkeypatch):
    import stock_daily_research.valuation as provider
    rows = [{"date": day, "close": "$100", "open": "$100", "high": high, "low": low, "volume": "1000"}
            for day, high, low in [("01/05/2025", "$1000", "$10"),
                                    ("11/04/2026", "$108", "$92"), ("11/05/2026", "$110", "$90"),
                                    ("11/06/2026", "$2000", "$1")]]
    class Response:
        def raise_for_status(self): pass
        def json(self): return {"data": {"tradesTable": {"rows": rows}}}
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response())
    snapshot = provider.fetch_nasdaq_us_price_valuation(TICKER, as_of=AT.date())
    assert snapshot.as_of_date == AT.date()
    assert snapshot.metrics["fifty_two_week_high"] == 110
    assert snapshot.metrics["fifty_two_week_low"] == 90
    assert from_52w_high_pct(item(snapshot)) == pytest.approx(-9.0909, abs=.001)


@pytest.mark.parametrize("rows", [[], [{"date": "bad"}], [
    {"date": "11/06/2026", "close": "$100", "open": "$100", "high": "$110", "low": "$90", "volume": "1000"}]])
def test_empty_malformed_or_future_only_history_is_unavailable(monkeypatch, rows):
    import stock_daily_research.valuation as provider
    class Response:
        def raise_for_status(self): pass
        def json(self): return {"data": {"tradesTable": {"rows": rows}}}
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response())
    with pytest.raises(ValueError, match="no usable daily prices"):
        provider.fetch_nasdaq_us_price_valuation(TICKER, as_of=AT.date())


def test_persisted_empty_values_override_yaml_defaults(tmp_path):
    configured = replace(TICKER, research=ResearchDefaults(thesis_text="YAML thesis", note="YAML note"),
                         plan=InvestmentPlan(bull_case="YAML bull", stop_loss="YAML stop"))
    assert _apply_plan_defaults({}, [configured])["META"].thesis_text == "YAML thesis"
    with init_db(tmp_path/"db.sqlite3") as conn:
        import_research_state_payload(conn, {"tickers": {"META": {"thesis_text": "", "note": "", "bull_case": "", "stop_loss": ""}}})
        state = _apply_plan_defaults(load_ticker_research_states(conn), [configured])["META"]
        assert (state.thesis_text, state.note, state.bull_case, state.stop_loss) == ("", "", "", "")


@pytest.mark.parametrize("checklist", [[], ["news"], ["earnings", "valuation", "news", "thesis"]])
def test_ordinary_save_preserves_review_timestamp_and_completion_records_once(tmp_path, checklist):
    stamp = datetime(2026, 11, 1, tzinfo=timezone.utc)
    status = "reviewed" if len(checklist) == 4 else "in-progress" if checklist else "not-reviewed"
    with init_db(tmp_path/"db.sqlite3") as conn:
        report = DailyReport(AT.date(), AT, [item()], research_states={"META": TickerResearchState(
            "META", checklist=checklist, review_status=status, last_reviewed_at=stamp)})
        save_report(conn, report)
        # Older HTML reports omit both metadata fields on ordinary save.
        payload = {"tickers": {"META": {"note": "updated", "checklist": checklist}}}
        import_research_state_payload(conn, payload)
        assert load_ticker_research_states(conn)["META"].last_reviewed_at == stamp
        payload["tickers"]["META"]["checklist"] = ["earnings", "valuation", "news", "thesis"]
        import_research_state_payload(conn, payload)
        completed = load_ticker_research_states(conn)["META"]
        assert completed.review_status == "reviewed"
        if len(checklist) != 4:
            assert completed.last_reviewed_at > stamp
        import_research_state_payload(conn, payload)
        assert load_ticker_research_states(conn)["META"].last_reviewed_at == completed.last_reviewed_at


def test_second_browser_save_cannot_restore_stale_review_metadata(tmp_path):
    old = datetime(2026, 11, 1, tzinfo=timezone.utc)
    with init_db(tmp_path/"db.sqlite3") as conn:
        seed = DailyReport(AT.date(), AT, [item()], research_states={"META": TickerResearchState(
            "META", checklist=["news"], review_status="in-progress", last_reviewed_at=old)})
        save_report(conn, seed)
        payload = {"tickers": {"META": {"checklist": ["earnings", "valuation", "news", "thesis"],
            "review_status": "in-progress", "last_reviewed_at": old.isoformat()}}}
        import_research_state_payload(conn, payload, preserve_review_metadata=True)
        first = load_ticker_research_states(conn)["META"]
        assert first.last_reviewed_at > old
        assert first.review_status == "reviewed"
        import_research_state_payload(conn, payload, preserve_review_metadata=True)
        second = load_ticker_research_states(conn)["META"]
        assert second.last_reviewed_at == first.last_reviewed_at
        assert second.review_status == "reviewed"
