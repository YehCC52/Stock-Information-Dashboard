import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from stock_daily_research.models import (
    DailyReport,
    EarningsDate,
    NewsArticle,
    PostEarningsReview,
    PositionConfig,
    TaiwanFuturesPosition,
    TaiwanInstitutionalMarketSnapshot,
    TaiwanMarketOverview,
    TaiwanMarketPulseSnapshot,
    TaiwanMarketStockSnapshot,
    TickerConfig,
    TickerHistoryPoint,
    TickerResearchState,
    TickerReport,
    ValuationSnapshot,
)
from stock_daily_research.storage import (
    export_research_state_payload,
    import_research_state_payload,
    init_db,
    load_fresh_taiwan_futures_positions,
    load_fresh_taiwan_institutional_market,
    load_fresh_taiwan_market_overview,
    load_fresh_taiwan_market_pulse,
    load_fresh_taiwan_market_stocks,
    load_latest_taiwan_market_pulse,
    load_latest_taiwan_market_stocks,
    load_fresh_valuation_snapshot,
    load_latest_valuation_metrics,
    load_latest_provenanced_valuation_metrics,
    load_latest_taiwan_market_overview,
    load_latest_taiwan_futures_positions,
    load_latest_taiwan_institutional_market,
    load_latest_valuation_snapshot,
    load_next_earnings_date,
    load_ticker_history,
    load_ticker_research_states,
    load_post_earnings_reviews,
    save_report,
    save_report_run,
    save_earnings,
    save_taiwan_market_overview,
    save_valuation,
)


def _make_article(ticker: str, url: str = "https://example.com/a") -> NewsArticle:
    return NewsArticle(
        ticker=ticker,
        title="Headline",
        source="Reuters",
        domain="reuters.com",
        published_at=datetime.now(timezone.utc),
        url=url,
        summary="",
        event_type="earnings",
        importance_score=1.0,
    )


def _make_earnings(ticker: str = "NVDA") -> EarningsDate:
    return EarningsDate(
        ticker=ticker,
        company_name="NVIDIA Corporation",
        earnings_date=date(2026, 5, 21),
        time_of_day="unknown",
        fiscal_quarter=None,
        fiscal_year=None,
        eps_estimate=None,
        revenue_estimate=None,
        source="yfinance",
        source_retrieved_at=datetime.now(timezone.utc),
    )


def _make_valuation(ticker: str = "NVDA", as_of: date = date(2026, 4, 27)) -> ValuationSnapshot:
    return ValuationSnapshot(
        ticker=ticker,
        as_of_date=as_of,
        source="yfinance",
        metrics={"market_cap": 100_000_000, "trailing_pe": 25.5, "peg_ratio": None},
        retrieved_at=datetime(2026, 4, 27, 8, 0, tzinfo=timezone.utc),
    )


def _wrap(ticker_symbol: str, articles=None, earnings=None, valuation=None) -> DailyReport:
    return DailyReport(
        report_date=date(2026, 4, 28),
        generated_at=datetime.now(timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol=ticker_symbol, company_name=f"{ticker_symbol} Inc"),
                articles=articles or [],
                x_signals=[],
                valuation=valuation,
                earnings=earnings,
            )
        ],
    )


def test_news_articles_unique_per_ticker_not_per_url(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    nvda_article = _make_article("NVDA")
    msft_article = _make_article("MSFT")  # same URL, different ticker

    with init_db(db_path) as conn:
        save_report(conn, _wrap("NVDA", articles=[nvda_article]))
        save_report(conn, _wrap("MSFT", articles=[msft_article]))
        rows = conn.execute("SELECT ticker FROM news_articles ORDER BY ticker").fetchall()

    assert [row[0] for row in rows] == ["MSFT", "NVDA"]


def test_save_article_preserves_row_id_on_refetch(tmp_path: Path) -> None:
    """Re-saving the same (ticker, url) must UPDATE in place, keeping the row id
    stable (the old INSERT OR REPLACE deleted + reinserted, churning the id)."""
    db_path = tmp_path / "stock.sqlite3"

    with init_db(db_path) as conn:
        save_report(conn, _wrap("NVDA", articles=[_make_article("NVDA", url="https://x/a")]))
        first_id = conn.execute("SELECT id FROM news_articles WHERE ticker='NVDA'").fetchone()[0]

        refetched = NewsArticle(
            ticker="NVDA", title="Updated headline", source="Reuters", domain="reuters.com",
            published_at=datetime.now(timezone.utc), url="https://x/a", summary="now with detail",
            event_type="earnings", importance_score=2.5,
        )
        save_report(conn, _wrap("NVDA", articles=[refetched]))
        rows = conn.execute(
            "SELECT id, title, importance_score FROM news_articles WHERE ticker='NVDA'"
        ).fetchall()

    assert len(rows) == 1
    assert rows[0][0] == first_id          # id preserved
    assert rows[0][1] == "Updated headline"  # fields updated
    assert rows[0][2] == 2.5


def test_earnings_dates_idempotent_across_runs(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    earnings = _make_earnings()

    with init_db(db_path) as conn:
        save_report(conn, _wrap("NVDA", earnings=earnings))
        save_report(conn, _wrap("NVDA", earnings=earnings))
        save_report(conn, _wrap("NVDA", earnings=earnings))
        count = conn.execute("SELECT COUNT(*) FROM earnings_dates").fetchone()[0]

    assert count == 1


def test_init_db_migrates_legacy_news_articles_unique(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    legacy_schema = """
    CREATE TABLE news_articles (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ticker TEXT NOT NULL,
      title TEXT NOT NULL,
      source TEXT NOT NULL,
      domain TEXT NOT NULL,
      published_at TEXT,
      url TEXT NOT NULL UNIQUE,
      summary TEXT NOT NULL,
      event_type TEXT NOT NULL,
      importance_score REAL NOT NULL
    );
    """
    with sqlite3.connect(db_path) as conn:
        conn.executescript(legacy_schema)
        conn.execute(
            "INSERT INTO news_articles (ticker, title, source, domain, published_at, url, summary, event_type, importance_score) "
            "VALUES ('NVDA', 't', 's', 'd', NULL, 'https://x/a', '', 'other', 0.3)"
        )

    with init_db(db_path) as conn:
        save_report(conn, _wrap("MSFT", articles=[_make_article("MSFT", url="https://x/a")]))
        tickers = [
            row[0]
            for row in conn.execute("SELECT ticker FROM news_articles ORDER BY ticker").fetchall()
        ]

    assert tickers == ["MSFT", "NVDA"]


def test_init_db_migrates_legacy_earnings_dates_no_unique(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    legacy_schema = """
    CREATE TABLE earnings_dates (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ticker TEXT NOT NULL,
      company_name TEXT NOT NULL,
      earnings_date TEXT,
      time_of_day TEXT NOT NULL,
      fiscal_quarter TEXT,
      fiscal_year INTEGER,
      eps_estimate REAL,
      revenue_estimate REAL,
      source TEXT NOT NULL,
      source_retrieved_at TEXT NOT NULL
    );
    """
    with sqlite3.connect(db_path) as conn:
        conn.executescript(legacy_schema)
        for _ in range(3):
            conn.execute(
                "INSERT INTO earnings_dates (ticker, company_name, earnings_date, time_of_day, source, source_retrieved_at) "
                "VALUES ('NVDA', 'NVIDIA', '2026-05-21', 'unknown', 'yfinance', '2026-04-28T00:00:00+00:00')"
            )

    with init_db(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM earnings_dates").fetchone()[0]
        save_report(conn, _wrap("NVDA", earnings=_make_earnings()))
        count_after = conn.execute("SELECT COUNT(*) FROM earnings_dates").fetchone()[0]

    assert count == 1  # dedup during migration
    assert count_after == 1  # idempotent on subsequent save


def test_news_daily_summary_upserts_on_same_day(tmp_path: Path) -> None:
    """Two runs on the same report_date for the same ticker should collapse to
    one row in news_daily_summary (last write wins), not produce duplicates."""
    db_path = tmp_path / "stock.sqlite3"

    same_day = date(2026, 5, 29)
    report_a = DailyReport(
        report_date=same_day,
        generated_at=datetime(2026, 5, 29, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[_make_article("NVDA", url="https://reuters.com/n1")],
                x_signals=[], valuation=None, earnings=None,
            )
        ],
    )
    report_b = DailyReport(
        report_date=same_day,
        generated_at=datetime(2026, 5, 29, 14, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[
                    _make_article("NVDA", url="https://reuters.com/n1"),
                    _make_article("NVDA", url="https://reuters.com/n2"),
                ],
                x_signals=[], valuation=None, earnings=None,
            )
        ],
    )

    with init_db(db_path) as conn:
        save_report_run(conn, report_a, html_path=str(tmp_path / "a.html"))
        save_report_run(conn, report_b, html_path=str(tmp_path / "b.html"))

        rows = conn.execute(
            "SELECT report_date, ticker, news_count, generated_at "
            "FROM news_daily_summary WHERE ticker = 'NVDA' ORDER BY generated_at"
        ).fetchall()

    assert len(rows) == 1, f"Expected single row after upsert, got {len(rows)}: {rows}"
    assert rows[0][2] == 2  # later run's news_count wins
    assert rows[0][3].startswith("2026-05-29T14")  # later generated_at


def test_news_daily_summary_dedup_migration(tmp_path: Path) -> None:
    """Pre-existing duplicate rows from before the UNIQUE index should be
    collapsed during init_db migration, keeping the latest generated_at."""
    db_path = tmp_path / "stock.sqlite3"
    # Open once to create base schema
    with init_db(db_path) as conn:
        pass

    # Drop the new unique index so we can insert duplicates simulating legacy state
    with sqlite3.connect(db_path) as raw:
        raw.execute("DROP INDEX IF EXISTS idx_summary_date_ticker_unique")
        for run_id, gen_at, count in [
            (1, "2026-05-29T08:00:00+00:00", 1),
            (2, "2026-05-29T12:00:00+00:00", 3),  # newer — should win
            (3, "2026-05-29T10:00:00+00:00", 2),
        ]:
            raw.execute(
                "INSERT INTO report_runs (report_date, generated_at, html_path, warning_count, created_at) "
                "VALUES (?, ?, '', 0, ?)",
                ("2026-05-29", gen_at, gen_at),
            )
            raw.execute(
                "INSERT INTO news_daily_summary "
                "(report_run_id, report_date, generated_at, ticker, news_count) "
                "VALUES (?, ?, ?, 'NVDA', ?)",
                (run_id, "2026-05-29", gen_at, count),
            )
        raw.commit()
        # Confirm the duplicates landed
        assert raw.execute(
            "SELECT COUNT(*) FROM news_daily_summary WHERE ticker='NVDA'"
        ).fetchone()[0] == 3

    # init_db should dedup
    with init_db(db_path) as conn:
        rows = conn.execute(
            "SELECT generated_at, news_count FROM news_daily_summary WHERE ticker='NVDA'"
        ).fetchall()

    assert len(rows) == 1
    assert rows[0][0].startswith("2026-05-29T12")
    assert rows[0][1] == 3


def test_load_latest_valuation_snapshot_returns_good_values(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    valuation = _make_valuation()

    with init_db(db_path) as conn:
        save_report(conn, _wrap("NVDA", valuation=valuation))
        loaded = load_latest_valuation_snapshot(conn, "NVDA", before_or_on=date(2026, 4, 28))

    assert loaded is not None
    assert loaded.as_of_date == date(2026, 4, 27)
    assert loaded.metrics["market_cap"] == 100_000_000
    assert loaded.metrics["trailing_pe"] == 25.5


def test_load_latest_valuation_metrics_uses_a_separate_latest_value_per_field(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    old = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 20),
        source="yfinance",
        metrics={"market_cap": 100_000_000, "forward_eps": 5.0},
        retrieved_at=datetime(2026, 4, 20, tzinfo=timezone.utc),
    )
    newer_partial = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 24),
        source="yfinance",
        metrics={"market_cap": None, "forward_eps": 6.0},
        retrieved_at=datetime(2026, 4, 24, tzinfo=timezone.utc),
    )

    with init_db(db_path) as conn:
        save_valuation(conn, old)
        save_valuation(conn, newer_partial)
        loaded = load_latest_valuation_metrics(
            conn,
            "NVDA",
            metric_names=("market_cap", "forward_eps"),
            before_or_on=date(2026, 4, 28),
            after_or_on=date(2026, 4, 1),
        )

    assert loaded["market_cap"] == (100_000_000, date(2026, 4, 20), "yfinance")
    assert loaded["forward_eps"] == (6.0, date(2026, 4, 24), "yfinance")


def test_load_latest_provenanced_valuation_metrics_keeps_original_field_age(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    merged_price = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 27),
        source="Nasdaq 公開歷史日線（美股價格備援）",
        metrics={
            "last_close": 202.0,
            "market_cap": 2_900_000_000_000,
            "forward_eps": 10.0,
            "fundamentals_as_of_dates": {
                "market_cap": "2026-04-20",
                "forward_eps": "2026-04-21",
            },
            "fundamentals_sources": {
                "market_cap": "yfinance",
                "forward_eps": "Nasdaq 公開摘要與 EPS（美股基本面備援）",
            },
        },
        retrieved_at=datetime(2026, 4, 28, tzinfo=timezone.utc),
    )

    with init_db(db_path) as conn:
        save_valuation(conn, merged_price)
        loaded = load_latest_provenanced_valuation_metrics(
            conn,
            "NVDA",
            metric_names=("market_cap", "forward_eps"),
            before_or_on=date(2026, 4, 28),
            after_or_on=date(2026, 4, 1),
            included_sources=(merged_price.source,),
        )

    assert loaded["market_cap"] == (2_900_000_000_000, date(2026, 4, 20), "yfinance")
    assert loaded["forward_eps"] == (
        10.0,
        date(2026, 4, 21),
        "Nasdaq 公開摘要與 EPS（美股基本面備援）",
    )


def test_load_latest_valuation_snapshot_combines_same_snapshot_rows_across_retrievals(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stock.sqlite3"
    with init_db(db_path) as conn:
        conn.execute(
            """
            INSERT INTO valuation_snapshots
            (ticker, as_of_date, source, metric_name, metric_value, retrieved_at)
            VALUES ('NVDA', '2026-04-28', 'yfinance', 'market_cap', '3000000000000',
                    '2026-04-28T08:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO valuation_snapshots
            (ticker, as_of_date, source, metric_name, metric_value, retrieved_at)
            VALUES ('NVDA', '2026-04-28', 'yfinance', 'last_close', '900',
                    '2026-04-28T09:00:00+00:00')
            """
        )
        loaded = load_latest_valuation_snapshot(
            conn,
            "NVDA",
            before_or_on=date(2026, 4, 28),
        )

    assert loaded is not None
    assert loaded.metrics["last_close"] == 900
    assert loaded.metrics["market_cap"] == 3_000_000_000_000
    assert loaded.retrieved_at == datetime(2026, 4, 28, 9, 0, tzinfo=timezone.utc)


def test_earnings_fallback_respects_historical_knowledge_cutoff(tmp_path: Path) -> None:
    report_date = date(2026, 4, 28)
    learned_later = EarningsDate(
        ticker="NVDA",
        company_name="NVIDIA Corporation",
        earnings_date=date(2026, 5, 20),
        time_of_day="after_market",
        fiscal_quarter="Q1",
        fiscal_year=2027,
        eps_estimate=1.0,
        revenue_estimate=10.0,
        source="yfinance",
        source_retrieved_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    with init_db(tmp_path / "stock.sqlite3") as conn:
        save_earnings(conn, learned_later)
        loaded = load_next_earnings_date(
            conn,
            "NVDA",
            on_or_after=report_date,
            known_on_or_before=report_date,
        )

    assert loaded is None


def test_research_state_export_import_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    report = DailyReport(
        report_date=date(2026, 4, 28),
        generated_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[],
                x_signals=[],
                valuation=None,
                earnings=None,
            )
        ],
        research_states={
            "NVDA": TickerResearchState(
                ticker="NVDA",
                tag="High conviction",
                thesis_state="active",
                thesis_trigger="guidance",
                note="Demand still broadening.",
                checklist=["earnings", "valuation", "news", "thesis"],
                revisit_date=date(2026, 5, 1),
                pinned=True,
                review_status="reviewed",
                last_reviewed_at=datetime(2026, 4, 28, 7, 30, tzinfo=timezone.utc),
            )
        },
        post_earnings_reviews={
            "NVDA": PostEarningsReview(
                ticker="NVDA",
                earnings_date=date(2026, 4, 27),
                eps="beat",
                revenue="beat",
                guide="up",
                eps_surprise_pct=8.2,
                revenue_surprise_pct=3.1,
                conclusion="Thesis intact.",
                next_step="Watch valuation reaction.",
            )
        },
    )

    with init_db(db_path) as conn:
        save_report(conn, report)
        payload = export_research_state_payload(conn)

    with init_db(tmp_path / "import.sqlite3") as conn:
        import_research_state_payload(conn, payload)
        state = load_ticker_research_states(conn, ["NVDA"])["NVDA"]
        review = load_post_earnings_reviews(conn, ["NVDA"])["NVDA"]

    assert payload["tickers"]["NVDA"]["thesis_state"] == "active"
    assert state.tag == "High conviction"
    assert state.checklist == ["earnings", "news", "thesis", "valuation"]
    assert state.pinned is True
    assert review.guide == "up"
    assert review.conclusion == "Thesis intact."


def test_research_state_plan_fields_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    report = DailyReport(
        report_date=date(2026, 4, 28),
        generated_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[],
                x_signals=[],
                valuation=None,
                earnings=None,
            )
        ],
        research_states={
            "NVDA": TickerResearchState(
                ticker="NVDA",
                bull_case="AI capex still rising into 2026",
                bear_case="Margin compression if Blackwell yield slips",
                entry_plan="Add on 20MA pullback, only if RSI < 65",
                add_zone="20MA retest, >= 1.5x avg volume",
                reduce_zone="RSI > 80 with volume divergence",
                stop_loss="Daily close below 50MA",
            )
        },
    )

    with init_db(db_path) as conn:
        save_report(conn, report)
        loaded = load_ticker_research_states(conn, ["NVDA"])["NVDA"]
        payload = export_research_state_payload(conn)

    assert loaded.bull_case == "AI capex still rising into 2026"
    assert loaded.stop_loss == "Daily close below 50MA"
    assert payload["tickers"]["NVDA"]["entry_plan"] == "Add on 20MA pullback, only if RSI < 65"

    with init_db(tmp_path / "import.sqlite3") as conn:
        import_research_state_payload(conn, payload)
        reimported = load_ticker_research_states(conn, ["NVDA"])["NVDA"]

    assert reimported.bear_case == "Margin compression if Blackwell yield slips"
    assert reimported.add_zone == "20MA retest, >= 1.5x avg volume"
    assert reimported.reduce_zone == "RSI > 80 with volume divergence"


def test_research_state_position_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    report = DailyReport(
        report_date=date(2026, 4, 28),
        generated_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[],
                x_signals=[],
                valuation=None,
                earnings=None,
            )
        ],
        research_states={
            "NVDA": TickerResearchState(
                ticker="NVDA",
                position=PositionConfig(
                    status="holding",
                    shares=12.5,
                    avg_cost=100.0,
                    portfolio_weight=6.25,
                    position_size=1400.0,
                    stop_loss=92.0,
                ),
            )
        },
    )

    with init_db(db_path) as conn:
        save_report(conn, report)
        loaded = load_ticker_research_states(conn, ["NVDA"])["NVDA"]
        payload = export_research_state_payload(conn)

    assert loaded.position is not None
    assert loaded.position.status == "holding"
    assert loaded.position.shares == 12.5
    assert payload["tickers"]["NVDA"]["position"]["portfolio_weight"] == 6.25

    with init_db(tmp_path / "import.sqlite3") as conn:
        import_research_state_payload(conn, payload)
        reimported = load_ticker_research_states(conn, ["NVDA"])["NVDA"]

    assert reimported.position is not None
    assert reimported.position.avg_cost == 100.0
    assert reimported.position.stop_loss == 92.0


def test_earnings_card_fields_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    report = DailyReport(
        report_date=date(2026, 4, 28),
        generated_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(
                ticker=TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation"),
                articles=[],
                x_signals=[],
                valuation=None,
                earnings=None,
            )
        ],
        research_states={
            "NVDA": TickerResearchState(
                ticker="NVDA",
                earnings_questions=["Data center growth?", "Margin trajectory?", "China exposure?"],
            )
        },
        post_earnings_reviews={
            "NVDA": PostEarningsReview(
                ticker="NVDA",
                earnings_date=date(2026, 4, 27),
                eps="beat",
                gross_margin_change="Up 120bps QoQ",
                management_keywords="demand, backlog, pricing",
                thesis_changed="no",
            )
        },
    )

    with init_db(db_path) as conn:
        save_report(conn, report)
        state = load_ticker_research_states(conn, ["NVDA"])["NVDA"]
        review = load_post_earnings_reviews(conn, ["NVDA"])["NVDA"]
        payload = export_research_state_payload(conn)

    assert state.earnings_questions == ["Data center growth?", "Margin trajectory?", "China exposure?"]
    assert review.gross_margin_change == "Up 120bps QoQ"
    assert review.management_keywords == "demand, backlog, pricing"
    assert review.thesis_changed == "no"

    with init_db(tmp_path / "import.sqlite3") as conn:
        import_research_state_payload(conn, payload)
        reimported_state = load_ticker_research_states(conn, ["NVDA"])["NVDA"]
        reimported_review = load_post_earnings_reviews(conn, ["NVDA"])["NVDA"]

    assert reimported_state.earnings_questions == ["Data center growth?", "Margin trajectory?", "China exposure?"]
    assert reimported_review.gross_margin_change == "Up 120bps QoQ"
    assert reimported_review.thesis_changed == "no"


def test_save_report_run_persists_history_points(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    ticker = TickerConfig(symbol="NVDA", company_name="NVIDIA Corporation")
    valuation_old = _make_valuation(as_of=date(2026, 4, 27))
    valuation_new = ValuationSnapshot(
        ticker="NVDA",
        as_of_date=date(2026, 4, 28),
        source="yfinance",
        metrics={
            "market_cap": 100_000_000,
            "trailing_pe": 120.0,
            "rsi_14": 73.0,
            "last_close": 110.0,
            "previous_close": 100.0,
        },
        retrieved_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
    )
    old_report = DailyReport(
        report_date=date(2026, 4, 27),
        generated_at=datetime(2026, 4, 27, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(ticker=ticker, articles=[], x_signals=[], valuation=valuation_old, earnings=None)
        ],
        research_states={"NVDA": TickerResearchState(ticker="NVDA", thesis_state="building", review_status="in-progress")},
    )
    article = _make_article("NVDA")
    new_report = DailyReport(
        report_date=date(2026, 4, 28),
        generated_at=datetime(2026, 4, 28, 8, 0, tzinfo=timezone.utc),
        ticker_reports=[
            TickerReport(ticker=ticker, articles=[article], x_signals=[], valuation=valuation_new, earnings=_make_earnings())
        ],
        research_states={"NVDA": TickerResearchState(ticker="NVDA", thesis_state="active", review_status="reviewed")},
    )

    with init_db(db_path) as conn:
        save_report(conn, old_report)
        save_report_run(conn, old_report)
        save_report(conn, new_report)
        save_report_run(
            conn,
            new_report,
            right_side_signals={
                "NVDA": {
                    "status": "Right-side ready",
                    "tone": "up",
                    "ready_count": 4,
                    "check_count": 4,
                    "entry_reference": 105.0,
                    "invalidation": 99.0,
                    "risk_pct": 5.71,
                }
            },
            score_snapshots={
                "NVDA": {
                    "data_date": date(2026, 4, 28),
                    "health_score": 78.0,
                    "health_trend_score": 82.0,
                    "health_momentum_score": 76.0,
                    "health_volume_score": 74.0,
                    "health_fundamental_score": 80.0,
                    "health_risk_score": 72.0,
                    "health_status": "強勢",
                    "health_coverage": 5,
                    "health_rule_version": "health-v1",
                    "right_side_score": 75.0,
                    "right_side_rule_version": "right-side-v1",
                }
            },
        )
        # A same-day regeneration without a score snapshot must not erase the
        # valid values already captured for that report date.
        save_report_run(
            conn,
            new_report,
            right_side_signals={
                "NVDA": {
                    "status": "Right-side ready",
                    "tone": "up",
                    "ready_count": 4,
                    "check_count": 4,
                    "entry_reference": 105.0,
                    "invalidation": 99.0,
                    "risk_pct": 5.71,
                }
            },
        )
        history = load_ticker_history(conn, ["NVDA"], report_date=date(2026, 4, 28), history_days=30)["NVDA"]

    assert len(history) == 2
    assert history[0].report_date == date(2026, 4, 28)
    assert history[0].thesis_state == "active"
    assert history[0].top_news_count == 1
    assert history[0].valuation_risk == "High"
    assert history[0].daily_change_pct == 10.0
    assert history[0].earnings_days == 23
    assert history[0].last_close == 110.0
    assert history[0].right_side_status == "Right-side ready"
    assert history[0].right_side_ready_count == 4
    assert history[0].right_side_check_count == 4
    assert history[0].score_data_date == date(2026, 4, 28)
    assert history[0].health_score == 78.0
    assert history[0].health_trend_score == 82.0
    assert history[0].health_fundamental_score == 80.0
    assert history[0].health_status == "強勢"
    assert history[0].health_coverage == 5
    assert history[0].health_rule_version == "health-v1"
    assert history[0].right_side_score == 75.0
    assert history[0].right_side_rule_version == "right-side-v1"
    assert history[0].signal_entry == 105.0
    assert history[0].signal_stop == 99.0
    assert history[0].signal_risk_pct == 5.71
    assert history[1].thesis_state == "building"


def test_init_db_migrates_score_history_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE news_daily_summary (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              report_run_id INTEGER NOT NULL,
              report_date TEXT NOT NULL,
              generated_at TEXT NOT NULL DEFAULT '',
              ticker TEXT NOT NULL,
              UNIQUE(report_run_id, ticker)
            )
            """
        )

    with init_db(db_path) as conn:
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(news_daily_summary)").fetchall()
        }

    assert {
        "score_data_date",
        "health_score",
        "health_trend_score",
        "health_momentum_score",
        "health_volume_score",
        "health_fundamental_score",
        "health_risk_score",
        "health_status",
        "health_coverage",
        "health_rule_version",
        "right_side_score",
        "right_side_rule_version",
    }.issubset(columns)

def _insert_valuation_row(conn, ticker: str, retrieved_at: datetime, last_close: float | None = 150.0) -> None:
    as_of = retrieved_at.date().isoformat()
    ts = retrieved_at.isoformat()
    rows = [
        (ticker, as_of, "yfinance", ts, "last_close", last_close),
        (ticker, as_of, "yfinance", ts, "market_cap", 1_000_000.0),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO valuation_snapshots (ticker, as_of_date, source, retrieved_at, metric_name, metric_value) VALUES (?,?,?,?,?,?)",
        rows,
    )
    conn.commit()


def test_load_fresh_valuation_snapshot_returns_fresh(tmp_path) -> None:
    db_path = tmp_path / "test.sqlite3"
    now = datetime.now(timezone.utc)
    fresh_at = now.replace(microsecond=0) - timedelta(hours=1)
    with init_db(db_path) as conn:
        _insert_valuation_row(conn, "NVDA", fresh_at)
        result = load_fresh_valuation_snapshot(conn, "NVDA", max_age_hours=4)
    assert result is not None
    assert result.ticker == "NVDA"
    assert result.metrics["last_close"] == 150.0


def test_load_fresh_valuation_snapshot_returns_none_for_stale(tmp_path) -> None:
    db_path = tmp_path / "test.sqlite3"
    now = datetime.now(timezone.utc)
    stale_at = now.replace(microsecond=0) - timedelta(hours=5)
    with init_db(db_path) as conn:
        _insert_valuation_row(conn, "NVDA", stale_at)
        result = load_fresh_valuation_snapshot(conn, "NVDA", max_age_hours=4)
    assert result is None


def test_load_fresh_valuation_snapshot_returns_none_when_empty(tmp_path) -> None:
    db_path = tmp_path / "test.sqlite3"
    with init_db(db_path) as conn:
        result = load_fresh_valuation_snapshot(conn, "NVDA", max_age_hours=4)
    assert result is None


def test_load_fresh_valuation_snapshot_skips_all_null_metrics(tmp_path) -> None:
    db_path = tmp_path / "test.sqlite3"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ts = now.isoformat()
    as_of = now.date().isoformat()
    with init_db(db_path) as conn:
        conn.execute(
            "INSERT INTO valuation_snapshots (ticker, as_of_date, source, retrieved_at, metric_name, metric_value) VALUES (?,?,?,?,?,?)",
            ("NVDA", as_of, "yfinance", ts, "market_cap", None),
        )
        conn.commit()
        result = load_fresh_valuation_snapshot(conn, "NVDA", max_age_hours=4)
    assert result is None


def _earnings_on(ticker: str, when: date) -> EarningsDate:
    return EarningsDate(
        ticker=ticker, company_name=f"{ticker} Inc", earnings_date=when, time_of_day="unknown",
        fiscal_quarter=None, fiscal_year=None, eps_estimate=None, revenue_estimate=None,
        source="yfinance", source_retrieved_at=datetime(2026, 6, 7, tzinfo=timezone.utc),
    )


def test_load_next_earnings_date_prefers_upcoming(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    with init_db(db_path) as conn:
        save_report(conn, _wrap("AVGO", earnings=_earnings_on("AVGO", date(2026, 6, 4))))
        save_report(conn, _wrap("AVGO", earnings=_earnings_on("AVGO", date(2026, 9, 4))))
        result = load_next_earnings_date(conn, "AVGO", on_or_after=date(2026, 6, 8))
    assert result is not None
    assert result.earnings_date == date(2026, 9, 4)


def test_load_next_earnings_date_never_treats_past_schedule_as_reported(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    with init_db(db_path) as conn:
        save_report(conn, _wrap("AVGO", earnings=_earnings_on("AVGO", date(2026, 6, 4))))
        result = load_next_earnings_date(conn, "AVGO", on_or_after=date(2026, 6, 8))
    assert result is None


def test_load_next_earnings_date_none_when_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    with init_db(db_path) as conn:
        result = load_next_earnings_date(conn, "AVGO", on_or_after=date(2026, 6, 8))
    assert result is None


def test_earnings_revision_cannot_resurrect_an_older_future_forecast(tmp_path: Path) -> None:
    from dataclasses import replace
    with init_db(tmp_path / "stock.sqlite3") as conn:
        old = replace(_earnings_on("META", date(2026, 10, 29)),
                      source_retrieved_at=datetime(2026, 8, 24, tzinfo=timezone.utc))
        revised = replace(old, earnings_date=date(2026, 10, 21),
                          source="Nasdaq/Zacks 公開財報日曆（已排程）",
                          source_retrieved_at=datetime(2026, 10, 21, tzinfo=timezone.utc))
        save_earnings(conn, old)
        save_earnings(conn, revised)
        assert load_next_earnings_date(conn, "META", on_or_after=date(2026, 10, 29),
                                       known_on_or_before=date(2026, 10, 29)) is None


def test_newer_earnings_revision_wins_over_an_earlier_upcoming_date(tmp_path: Path) -> None:
    from dataclasses import replace
    with init_db(tmp_path / "stock.sqlite3") as conn:
        old = replace(_earnings_on("AAPL", date(2026, 10, 29)),
                      source_retrieved_at=datetime(2026, 10, 9, tzinfo=timezone.utc))
        revised = replace(old, earnings_date=date(2026, 11, 2),
                          source="Nasdaq/Zacks 公開財報日曆（已排程）",
                          source_retrieved_at=datetime(2026, 10, 28, tzinfo=timezone.utc))
        save_earnings(conn, old)
        save_earnings(conn, revised)
        loaded = load_next_earnings_date(conn, "AAPL", on_or_after=date(2026, 10, 29),
                                         known_on_or_before=date(2026, 10, 29))
        assert loaded == revised


def test_load_fresh_valuation_snapshot_requires_last_close(tmp_path) -> None:
    db_path = tmp_path / "test.sqlite3"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ts = now.isoformat()
    as_of = now.date().isoformat()
    with init_db(db_path) as conn:
        conn.execute(
            "INSERT INTO valuation_snapshots (ticker, as_of_date, source, retrieved_at, metric_name, metric_value) VALUES (?,?,?,?,?,?)",
            ("NVDA", as_of, "yfinance", ts, "market_cap", 1_000_000.0),
        )
        conn.commit()
        result = load_fresh_valuation_snapshot(conn, "NVDA", max_age_hours=4)
    assert result is None


def _taiwan_market_overview(retrieved_at: datetime) -> TaiwanMarketOverview:
    return TaiwanMarketOverview(
        as_of_date=date(2026, 7, 28),
        margin_maintenance_ratio_estimate=163.08,
        collateral_value_thousand_twd=889_641_682.48,
        financing_balance_thousand_twd=545_534_811.0,
        previous_financing_balance_thousand_twd=568_663_408.0,
        priced_margin_units=9_094_733.0,
        total_margin_units=9_096_008.0,
        price_coverage_pct=99.99,
        priced_security_count=1_218,
        margin_security_count=1_223,
        source="TWSE MI_MARGN / MI_INDEX",
        retrieved_at=retrieved_at,
    )


def test_taiwan_market_overview_round_trip_and_date_boundary(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    overview = _taiwan_market_overview(
        datetime.now(timezone.utc).replace(microsecond=0)
    )

    with init_db(db_path) as conn:
        save_taiwan_market_overview(conn, overview)
        fresh = load_fresh_taiwan_market_overview(
            conn,
            before_or_on=date(2026, 7, 29),
        )
        latest = load_latest_taiwan_market_overview(
            conn,
            before_or_on=date(2026, 7, 28),
        )
        too_early = load_latest_taiwan_market_overview(
            conn,
            before_or_on=date(2026, 7, 27),
        )

    assert fresh == overview
    assert latest == overview
    assert too_early is None


def test_fresh_taiwan_market_overview_rejects_stale_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    stale = _taiwan_market_overview(
        datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=5)
    )

    with init_db(db_path) as conn:
        save_taiwan_market_overview(conn, stale)
        result = load_fresh_taiwan_market_overview(
            conn,
            before_or_on=date(2026, 7, 29),
            max_age_hours=4,
        )

    assert result is None


def test_taiwan_institutional_and_futures_round_trip(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    retrieved_at = datetime.now(timezone.utc).replace(microsecond=0)
    spot = [
        TaiwanInstitutionalMarketSnapshot(
            as_of_date=date(2026, 8, 5),
            market="twse",
            foreign_net_twd=10_000_000_000.0,
            investment_trust_net_twd=2_000_000_000.0,
            dealer_net_twd=-1_000_000_000.0,
            total_net_twd=11_000_000_000.0,
            source="TWSE BFI82U",
            retrieved_at=retrieved_at,
        ),
        TaiwanInstitutionalMarketSnapshot(
            as_of_date=date(2026, 8, 5),
            market="tpex",
            foreign_net_twd=-500_000_000.0,
            investment_trust_net_twd=100_000_000.0,
            dealer_net_twd=50_000_000.0,
            total_net_twd=-350_000_000.0,
            source="TPEx 3insti_summary",
            retrieved_at=retrieved_at,
        ),
    ]
    positions = [
        TaiwanFuturesPosition(
            as_of_date=date(2026, 8, 5) - timedelta(days=offset),
            contract_code="TX",
            institution=institution,
            trading_long=1_000,
            trading_short=1_200,
            trading_net=-200,
            open_interest_long=10_000,
            open_interest_short=90_000 - offset * 1_000,
            open_interest_net=-80_000 + offset * 1_000,
            source="TAIFEX",
            retrieved_at=retrieved_at,
        )
        for offset in range(6)
        for institution in ("foreign", "investment_trust")
    ]
    report = DailyReport(
        report_date=date(2026, 8, 6),
        generated_at=retrieved_at,
        ticker_reports=[],
        taiwan_institutional_market=spot,
        taiwan_futures_positions=positions,
    )

    with init_db(db_path) as conn:
        save_report(conn, report)
        fresh_spot = load_fresh_taiwan_institutional_market(
            conn,
            before_or_on=report.report_date,
        )
        latest_spot = load_latest_taiwan_institutional_market(
            conn,
            before_or_on=report.report_date,
        )
        fresh_positions = load_fresh_taiwan_futures_positions(
            conn,
            before_or_on=report.report_date,
            session_limit=3,
        )
        latest_positions = load_latest_taiwan_futures_positions(
            conn,
            before_or_on=report.report_date,
            session_limit=5,
        )
        before_disclosure = load_latest_taiwan_institutional_market(
            conn,
            before_or_on=date(2026, 8, 4),
        )

    assert {item.market for item in fresh_spot} == {"twse", "tpex"}
    assert latest_spot == fresh_spot
    assert len({item.as_of_date for item in fresh_positions}) == 3
    assert len(fresh_positions) == 6
    assert len({item.as_of_date for item in latest_positions}) == 5
    assert len(latest_positions) == 10
    assert before_disclosure == []

def test_taiwan_market_pulse_and_stocks_round_trip(tmp_path: Path) -> None:
    db_path = tmp_path / "stock.sqlite3"
    retrieved_at = datetime.now(timezone.utc).replace(microsecond=0)
    pulses = [
        TaiwanMarketPulseSnapshot(
            as_of_date=date(2026, 8, 5) - timedelta(days=offset),
            market=market,
            index_name="TAIEX" if market == "twse" else "OTC",
            index_close=24_000.0 if market == "twse" else 250.0,
            index_change_pct=1.2 - offset,
            turnover_twd=500_000_000_000.0,
            advancers=600,
            decliners=300,
            unchanged=100,
            limit_up=20,
            limit_down=5,
            source="official",
            retrieved_at=retrieved_at,
        )
        for offset in range(2)
        for market in ("twse", "tpex")
    ]
    stocks = [
        TaiwanMarketStockSnapshot(
            as_of_date=date(2026, 8, 5) - timedelta(days=offset),
            market="twse",
            symbol="2330.TW",
            company_name="TSMC",
            industry_code="24",
            industry_name="Semiconductor",
            close=1_000.0 - offset * 10,
            change_pct=1.0,
            trading_shares=10_000_000.0,
            turnover_twd=10_000_000_000.0,
            foreign_net_shares=2_000_000.0 if offset == 0 else None,
            investment_trust_net_shares=100_000.0 if offset == 0 else None,
            dealer_net_shares=-50_000.0 if offset == 0 else None,
            institutional_net_shares=2_050_000.0 if offset == 0 else None,
            source="official",
            retrieved_at=retrieved_at,
        )
        for offset in range(2)
    ]
    report = DailyReport(
        report_date=date(2026, 8, 6),
        generated_at=retrieved_at,
        ticker_reports=[],
        taiwan_market_pulse=pulses,
        taiwan_market_stocks=stocks,
    )

    with init_db(db_path) as conn:
        save_report(conn, report)
        fresh_pulse = load_fresh_taiwan_market_pulse(
            conn,
            before_or_on=report.report_date,
            session_limit=6,
        )
        fresh_stocks = load_fresh_taiwan_market_stocks(
            conn,
            before_or_on=report.report_date,
            session_limit=6,
        )
        latest_pulse = load_latest_taiwan_market_pulse(
            conn,
            before_or_on=report.report_date,
            session_limit=1,
        )
        latest_stocks = load_latest_taiwan_market_stocks(
            conn,
            before_or_on=report.report_date,
            session_limit=1,
        )

    assert len(fresh_pulse) == len(pulses)
    assert set(fresh_pulse) == set(pulses)
    assert fresh_stocks == sorted(
        stocks,
        key=lambda item: (item.as_of_date, item.market, item.symbol),
        reverse=True,
    )
    assert {item.as_of_date for item in latest_pulse} == {date(2026, 8, 5)}
    assert [item.as_of_date for item in latest_stocks] == [date(2026, 8, 5)]
