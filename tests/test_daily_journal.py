from dataclasses import replace
from datetime import date, datetime, timezone
import json

import pytest

from stock_daily_research.daily_journal import build_daily_journal, compact_daily_brief, publish_daily_review
from stock_daily_research.models import (
    DailyReport, EarningsDate, NewsArticle, PositionConfig, TickerConfig,
    TickerHistoryPoint, TickerReport, TickerResearchState, TradeFill, TradeJournalEntry, ValuationSnapshot,
)
from stock_daily_research.report import validate_report_paths, write_report


DAY = date(2026, 10, 28)
NOW = datetime(2026, 10, 28, 10, tzinfo=timezone.utc)


def _item(symbol="NVDA", market="us", currency="USD", fundamentals=True):
    return TickerReport(
        ticker=TickerConfig(symbol, symbol, market=market, currency=currency,
                            has_fundamentals=fundamentals,
                            position=PositionConfig(status="holding", stop_loss=90)),
        articles=[], x_signals=[], earnings=None,
        valuation=ValuationSnapshot(symbol, DAY, "test dated source", {
            "last_close": 100, "previous_close": 99, "rsi_14": 55,
            "price_history_as_of_date": "2026-10-27",
        }, NOW),
    )


def _report(items=None, **kwargs):
    return DailyReport(DAY, NOW, [_item()] if items is None else items, **kwargs)


def _point(day, score, *, data_day=None, rule="v1", thesis="active"):
    return TickerHistoryPoint(
        report_date=day, generated_at=datetime.combine(day, NOW.timetz()), ticker="NVDA",
        score_data_date=data_day or day, health_score=score, health_rule_version=rule,
        thesis_state=thesis,
    )


def test_each_market_uses_only_its_own_symbols_and_preserves_price_provenance():
    items = [_item(), _item("2330.TW", "twse", "TWD"),
             _item("6488.TWO", "tpex", "TWD"), _item("BTC-USD", "crypto", fundamentals=False)]
    states = {i.ticker.symbol: TickerResearchState(i.ticker.symbol, thesis_state="broken") for i in items}
    daily = build_daily_journal(_report(items, research_states=states))
    for market, allowed in zip(daily["markets"], [{"NVDA"}, {"2330.TW", "6488.TWO"}, {"BTC-USD"}]):
        assert market["count"] == len(allowed)
        assert market["sources"] == ["test dated source"]
        assert market["data_dates"] == ["2026-10-27"]
        serialized = json.dumps(market, ensure_ascii=False)
        for symbol in {i.ticker.symbol for i in items} - allowed:
            assert symbol not in serialized
        assert all(any(symbol in row["headline"] for symbol in allowed) for row in market["priorities"])


def test_missing_prices_and_empty_watchlist_do_not_claim_a_quiet_market():
    context = build_daily_journal(_report([replace(_item(), valuation=None)]))
    assert "缺少可用價格" in context["markets"][0]["takeaway"]
    assert context["markets"][0]["priced"] == 0
    empty = build_daily_journal(_report([]))
    assert all(m["count"] == 0 and "尚未設定" in m["takeaway"] for m in empty["markets"])


def test_changes_compare_previous_report_date_and_ignore_future_rows():
    points = [_point(date(2026, 10, 29), 99), _point(DAY, 74),
              _point(date(2026, 10, 26), 60)]
    daily = build_daily_journal(_report(ticker_history={"NVDA": points}))
    changes = daily["markets"][0]["changes"]
    assert len(changes) == 1
    assert "2026-10-26" in changes[0]["headline"]
    assert "60 → 74（+14）" in changes[0]["detail"]
    assert "99" not in changes[0]["detail"]


@pytest.mark.parametrize("same_data,new_rule", [(True, False), (False, True)])
def test_weekend_replays_and_rule_resets_are_not_new_score_signals(same_data, new_rule):
    prior_day = date(2026, 10, 27)
    points = [_point(DAY, 90, data_day=prior_day if same_data else DAY,
                     rule="v2" if new_rule else "v1"), _point(prior_day, 50)]
    daily = build_daily_journal(_report(ticker_history={"NVDA": points}))
    assert daily["markets"][0]["changes"] == []


def test_crypto_and_etfs_skip_meaningless_earnings_and_undated_news():
    items = [_item("SPY", fundamentals=False), _item("BTC-USD", "crypto", fundamentals=False)]
    earnings = EarningsDate("SPY", "SPY", DAY, "unknown", None, None, None, None, "invalid", NOW)
    news = NewsArticle("SPY", "Undated", "Reuters", "reuters.com", None,
                       "https://reuters.com/undated", "", "other", 99)
    items = [replace(i, earnings=earnings, articles=[news]) for i in items]
    context = build_daily_journal(_report(items))
    assert all(not m["events"] and not m["news"] for m in context["markets"])


def test_review_is_escaped_bound_to_evidence_and_hidden_after_refresh(tmp_path):
    report = _report()
    paths = write_report(report, tmp_path)
    context = json.loads(paths.daily_context.read_text())
    text = "今天先確認風險。\n<script>alert('x')</script>"
    publish_daily_review(paths.html.parent, DAY, text, context["fingerprint"])
    assert "今日解讀" in paths.daily_html.read_text()
    assert "<script>alert('x')</script>" not in paths.daily_html.read_text()
    assert "&lt;script&gt;" in paths.daily_html.read_text()
    assert text in paths.daily_markdown.read_text()
    # An identical offline regeneration can retain the verified review.
    write_report(report, tmp_path)
    assert json.loads(paths.daily_context.read_text())["review"] == text
    # A refresh changes its inputs; the old review cannot follow new evidence.
    refreshed = replace(report, warnings=["來源已更新"])
    write_report(refreshed, tmp_path)
    assert json.loads(paths.daily_context.read_text())["review"] == ""
    assert json.loads(paths.daily_context.read_text())["previous_review"] == text
    assert "報表已更新，閱讀解讀待更新。" in paths.daily_html.read_text()
    assert text not in paths.daily_markdown.read_text()
    with pytest.raises(ValueError, match="報表已更新"):
        publish_daily_review(paths.html.parent, DAY, text, context["fingerprint"])


def test_modified_report_and_missing_diary_fail_publication_validation(tmp_path):
    paths = write_report(_report(), tmp_path)
    context = json.loads(paths.daily_context.read_text())
    paths.markdown.write_text(paths.markdown.read_text()+"changed")
    with pytest.raises(ValueError, match="報表已更新"):
        publish_daily_review(paths.html.parent, DAY, "review", context["fingerprint"])
    with pytest.raises(RuntimeError, match="Daily 日記產物檢查失敗"):
        validate_report_paths(paths, DAY)
    write_report(_report(), tmp_path)
    paths.daily_html.unlink()
    with pytest.raises(RuntimeError, match="Daily 日記產物檢查失敗"):
        validate_report_paths(paths, DAY)


def test_concentration_is_not_hidden_behind_repeated_missing_stop_warnings():
    items = [replace(_item(symbol), ticker=replace(_item(symbol).ticker,
              position=PositionConfig(status="holding", portfolio_weight=weight)))
             for symbol, weight in [("A", 10), ("B", 10), ("C", 10), ("MU", 25)]]
    daily = build_daily_journal(_report(items))
    assert daily["markets"][0]["risks"][0]["headline"] == "MU"
    assert "25.0%" in daily["markets"][0]["risks"][0]["detail"]


def test_unknown_earnings_date_keeps_diary_readable():
    earnings = EarningsDate("NVDA", "NVDA", None, "unknown", None, None, None, None, "yfinance", NOW)
    daily = build_daily_journal(_report([replace(_item(), earnings=earnings)]))
    assert daily["markets"][0]["events"] == []


def test_daily_digest_shows_new_risk_and_dated_executions_but_skips_plans(tmp_path):
    mu = _item("MU")
    mu = replace(mu, ticker=replace(mu.ticker, position=replace(mu.ticker.position, portfolio_weight=21.25)),
                 earnings=EarningsDate("MU", "MU", date(2026, 11, 3), "before_market",
                                       None, None, None, None, "Test exchange", NOW),
                 valuation=replace(mu.valuation, metrics={**mu.valuation.metrics,
                     "price_basis": "completed_daily_close", "chart_dates_60": ["2026-10-26", "2026-10-27"],
                     "chart_close_60": [99, 100], "chart_sma20_60": [98, 101]}))
    flat = _item("FLAT")
    flat = replace(flat, ticker=replace(flat.ticker, position=PositionConfig()))
    tw = _item("2330.TW", market="twse", currency="TWD")
    us_date = date(2026, 10, 27)
    trades = [
        TradeJournalEntry("open", "MU", fills=[TradeFill("old", "buy", date(2026, 10, 26), 98, 10),
                                               TradeFill("filled", "sell", us_date, 100, 2)]),
        TradeJournalEntry("planned", "MU", status="planned", entry_date=us_date, entry_price=99, shares=30),
        TradeJournalEntry("cancelled", "MU", status="cancelled", entry_date=us_date, entry_price=99, shares=40),
        TradeJournalEntry("tw", "2330.TW", market="twse", currency="TWD", entry_date=DAY, entry_price=1200, shares=10),
    ]
    paths = write_report(_report([mu, flat, tw], trade_journal=trades), tmp_path)
    context = validate_report_paths(paths, DAY)
    us, taiwan, crypto = context["markets"]
    assert us["events"][0]["headline"] == "MU｜財報倒數 6 天"
    assert us["executions"] == [{"date": "2026-10-27", "symbol": "MU", "side": "sell",
                                 "price": 100.0, "shares": 2.0, "currency": "USD"}]
    assert taiwan["executions"][0]["currency"] == "TWD" and crypto["executions"] == []
    markdown = paths.daily_markdown.read_text()
    assert "21.25%" in markdown and "20MA USD 101.00" in markdown
    assert "2026-10-27 · 美股 · MU · 賣出 · 數量 2 · 成交價 USD 100" in markdown
    assert "FLAT" not in markdown and "數量 30" not in markdown and "數量 40" not in markdown


def test_review_rejects_a_changed_portfolio_brief_even_when_prices_are_identical(tmp_path):
    paths = write_report(_report(), tmp_path)
    context = json.loads(paths.daily_context.read_text())
    paths.brief.write_text(paths.brief.read_text()+"\n持倉比重已變動")
    with pytest.raises(ValueError, match="報表已更新"):
        publish_daily_review(paths.html.parent, DAY, "old portfolio review", context["fingerprint"])


def test_legacy_archive_can_be_verified_without_requiring_new_daily_files(tmp_path):
    paths = write_report(_report(), tmp_path)
    for path in [paths.daily_html, paths.daily_markdown, paths.daily_context]:
        path.unlink()
    validate_report_paths(paths, DAY, require_daily=False)
    with pytest.raises(RuntimeError, match="Daily 日記產物檢查失敗"):
        validate_report_paths(paths, DAY)


def test_separate_daily_folder_keeps_report_and_ticker_links_valid(tmp_path):
    paths = write_report(_report(), tmp_path / "reports")
    archive = tmp_path / "daily" / "2026" / "10"
    html = (archive / "2026-10-28-daily.html").read_text()
    markdown = (archive / "2026-10-28-daily.md").read_text()
    href = "../../../reports/2026/10/2026-10-28.html"
    assert f'href="{href}"' in html
    assert href in markdown
    assert (archive / href).resolve() == paths.html.resolve()
    assert paths.daily_html.exists() and paths.daily_context.exists()
    assert not list(archive.glob("*.json"))


def test_separate_daily_folder_tracks_new_reviews_and_report_refreshes(tmp_path):
    report = _report()
    paths = write_report(report, tmp_path / "reports")
    archive = tmp_path / "daily" / "2026" / "10"
    context = json.loads(paths.daily_context.read_text())
    publish_daily_review(paths.html.parent, DAY, "已核對報表的今日解讀", context["fingerprint"])
    assert "已核對報表的今日解讀" in (archive / "2026-10-28-daily.html").read_text()
    assert "已核對報表的今日解讀" in (archive / "2026-10-28-daily.md").read_text()
    write_report(replace(report, warnings=["報表資料已更新"]), tmp_path / "reports")
    assert "報表已更新，閱讀解讀待更新。" in (archive / "2026-10-28-daily.html").read_text()
    validate_report_paths(paths, DAY)
    assert not list(archive.glob("*.tmp"))


def test_daily_stays_short_even_with_legacy_reviews_and_many_market_rows(tmp_path):
    report = _report()
    paths = write_report(report, tmp_path / "reports")
    context = json.loads(paths.daily_context.read_text())
    legacy = "過長的舊解讀" * 100
    (paths.html.parent / "2026-10-28-daily-review.json").write_text(json.dumps({
        "fingerprint": context["fingerprint"], "review": legacy, "reviewed_at": NOW.isoformat(),
    }))
    write_report(report, tmp_path / "reports")
    markdown = paths.daily_markdown.read_text()
    assert legacy not in markdown
    assert legacy not in paths.daily_html.read_text()
    assert "重點新聞" not in markdown and "未來七天財報" not in markdown
    assert len(markdown) < 600
    assert json.loads(paths.daily_context.read_text())["review"] == legacy


def test_report_daily_entry_redirects_to_one_canonical_file(tmp_path):
    paths = write_report(_report(), tmp_path / "reports")
    alias = paths.daily_html.read_text()
    canonical = tmp_path / "daily/2026/10/2026-10-28-daily.html"
    assert 'content="0;url=../../../daily/2026/10/2026-10-28-daily.html"' in alias
    assert 'location.replace(' in alias
    assert "今天先核對" not in alias
    assert 'name="stock-daily-version"' in canonical.read_text()
    validate_report_paths(paths, DAY)
    canonical.write_text(canonical.read_text().replace('name="stock-daily-version"', 'name="broken-version"'))
    with pytest.raises(RuntimeError, match="版本不一致"):
        validate_report_paths(paths, DAY)


def test_rerun_with_identical_evidence_keeps_review_but_changed_data_invalidates_it(tmp_path):
    from datetime import timedelta
    report = _report()
    paths = write_report(report, tmp_path)
    context = json.loads(paths.daily_context.read_text())
    publish_daily_review(paths.html.parent, DAY, "結論：先核對持倉風險。", context["fingerprint"])
    rerun = replace(report, generated_at=report.generated_at + timedelta(hours=1))
    write_report(rerun, tmp_path)
    after = json.loads(paths.daily_context.read_text())
    assert after["fingerprint"] != context["fingerprint"]
    assert after["review"] == "結論：先核對持倉風險。"
    changed_item = replace(report.ticker_reports[0], valuation=replace(
        report.ticker_reports[0].valuation, metrics={"last_close": 80, "previous_close": 100},
    ))
    write_report(replace(rerun, ticker_reports=[changed_item]), tmp_path)
    assert json.loads(paths.daily_context.read_text())["review"] == ""


def test_report_refresh_cannot_interleave_with_review_publication(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import stock_daily_research.daily_journal as module
    report = _report()
    paths = write_report(report, tmp_path / "reports")
    context = json.loads(paths.daily_context.read_text())
    entered, release, report_started = Event(), Event(), Event()
    original = module._atomic_write

    def delayed_write(target, content):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        original(target, content)

    monkeypatch.setattr(module, "_atomic_write", delayed_write)
    changed = replace(report, warnings=["新版價格資料已更新"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        review = pool.submit(publish_daily_review, paths.html.parent, DAY, "先核對風險。", context["fingerprint"])
        assert entered.wait(10)

        def refresh():
            report_started.set()
            return write_report(changed, tmp_path / "reports")

        refreshed = pool.submit(refresh)
        assert report_started.wait(10)
        assert not refreshed.done()
        release.set()
        review.result(timeout=10)
        refreshed.result(timeout=10)
    latest = json.loads(paths.daily_context.read_text())
    assert latest["review"] == ""
    assert latest["warnings"] == ["新版價格資料已更新"]
    validate_report_paths(paths, DAY)
    with pytest.raises(ValueError, match="報表已更新"):
        publish_daily_review(paths.html.parent, DAY, "舊資料解讀", context["fingerprint"])


def test_compact_brief_caps_highlights_and_preserves_market_identity():
    items = [_item(), _item("2330.TW", "twse", "TWD"), _item("BTC-USD", "crypto", fundamentals=False)]
    daily = build_daily_journal(_report(items))
    for market in daily["markets"]:
        market["risks"] = [{"headline": f"{market['label']}風險{i}", "detail": "核對原計畫",
                            "anchor": f"#{market['key']}-{i}"} for i in range(8)]
    brief = compact_daily_brief(daily)
    assert len(brief["points"]) <= 3
    assert "核對" in brief["next_action"]
    assert all(point["href"].startswith(daily["report_file"]) for point in brief["points"])


def test_publishing_an_overlong_review_fails_without_overwriting_the_daily(tmp_path):
    paths = write_report(_report(), tmp_path)
    before = paths.daily_markdown.read_bytes()
    context = json.loads(paths.daily_context.read_text())
    with pytest.raises(ValueError, match="最多 300 字元"):
        publish_daily_review(paths.html.parent, DAY, "字" * 301, context["fingerprint"])
    assert paths.daily_markdown.read_bytes() == before


def test_review_publication_waits_for_another_process(tmp_path):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    paths = write_report(_report(), tmp_path / "reports")
    context = json.loads(paths.daily_context.read_text())
    ready, release = tmp_path / "ready", tmp_path / "release"
    code = """
from datetime import date
from pathlib import Path
import sys, time
from stock_daily_research.publication import report_publication_lock
with report_publication_lock(Path(sys.argv[1]), date.fromisoformat(sys.argv[2])):
    Path(sys.argv[3]).touch()
    deadline = time.monotonic() + 15
    while not Path(sys.argv[4]).exists():
        if time.monotonic() > deadline:
            raise TimeoutError("parent did not release publication lock")
        time.sleep(0.01)
"""
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    child = subprocess.Popen([sys.executable, "-B", "-c", code, str(paths.html.parent),
                              DAY.isoformat(), str(ready), str(release)], env=environment)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert child.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with ThreadPoolExecutor(max_workers=1) as pool:
            published = pool.submit(publish_daily_review, paths.html.parent, DAY,
                                    "先核對持倉風險。", context["fingerprint"])
            try:
                with pytest.raises(TimeoutError):
                    published.result(timeout=0.2)
            finally:
                release.touch()
            published.result(timeout=10)
        assert child.wait(timeout=10) == 0
        validate_report_paths(paths, DAY)
        assert json.loads(paths.daily_context.read_text())["review"] == "先核對持倉風險。"
    finally:
        release.touch()
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)
