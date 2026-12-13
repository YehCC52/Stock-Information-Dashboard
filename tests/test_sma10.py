from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import csv
import json
import sqlite3
import struct

import pytest

from stock_daily_research.config import load_config
from stock_daily_research.daily_journal import _evidence_fingerprint
from stock_daily_research.market_sessions import is_market_session, latest_completed_session_day
from stock_daily_research.models import DailyReport, Sma10Settings, TickerConfig, TickerReport, ValuationSnapshot
from stock_daily_research.report import (
    right_side_check, right_side_execution_plan, right_side_score,
    sma10_monitor_view, sma10_priority_view, validate_report_paths, write_report,
)
from stock_daily_research.sma10 import (
    _cached_fetch, _record_episode, _reserve_alpha_quota, _save_fetch, _stability, assess_sources, build_sma10_monitor, calculate_reference,
)
from stock_daily_research.sma10_provider import _normalize_rows
from stock_daily_research.storage import backup_database, init_db


def _bars(closes, end=date(2026, 12, 3)):
    days = []
    cursor = end
    while len(days) < len(closes):
        if is_market_session(cursor, "us"):
            days.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return [{"date": day, "open": value, "high": value + 1, "low": max(0.01, value - 1),
             "close": value, "volume": 1000.0} for day, value in zip(reversed(days), closes)]


def _sources(bars):
    return {
        "yahoo": {"source": "yahoo", "bars": bars, "splits": [], "basis": "SPLIT_ADJUSTED",
                  "identity_verified": True, "corporate_actions_known": True},
        "nasdaq": {"source": "nasdaq", "bars": [dict(bar) for bar in bars], "splits": [], "basis": "UNKNOWN"},
    }


def test_reference_each_days_own_average_and_no_new_add_signal():
    first = calculate_reference(_bars([100] * 12 + [90]))
    second = calculate_reference(_bars([100] * 12 + [90, 89]))
    third = calculate_reference(_bars([100] * 12 + [90, 89, 88]))
    reclaimed = calculate_reference(_bars([100] * 12 + [90, 89, 88, 110]))
    assert (first["signal"], first["consecutive_below_days"]) == ("HOLD_WATCH", 1)
    assert (second["signal"], second["consecutive_below_days"]) == ("REDUCE_CANDIDATE", 2)
    assert second["streak_is_exact"] is True
    assert (third["signal"], third["consecutive_below_days"]) == ("RISK_CONTROL", 3)
    assert reclaimed["signal"] == "ABOVE_OR_ON"
    assert reclaimed["consecutive_below_days"] == 0
    assert reclaimed["consecutive_on_above_days"] == 1
    assert reclaimed["above_streak_is_exact"] is True
    assert third["consecutive_on_above_days"] == 0
    always_on = calculate_reference(_bars([100] * 12))
    assert always_on["consecutive_on_above_days"] == 3
    assert always_on["above_streak_is_exact"] is False
    assert reclaimed["next_flat_close"] == 100


def test_average_math_and_two_percent_boundary():
    result = calculate_reference(_bars(list(range(100, 111))))
    assert result["sma10"] == 105.5
    assert result["previous_sma10"] == 104.5
    assert result["sma_direction"] == "UP"
    at = calculate_reference(_bars([100] * 12 + [102, 98]))
    outside = calculate_reference(_bars([100] * 12 + [102.01, 97.99]))
    assert at["sma10"] == 100 and at["deviation_pct"] == -2 and at["near_ma"] is True
    assert outside["deviation_pct"] == -2.01 and outside["near_ma"] is False
    assert calculate_reference(_bars([100] * 9))["signal"] == "SIGNAL_UNAVAILABLE"


def test_unknown_streak_origin_is_lower_bound_and_never_fakes_new_second_day():
    result = calculate_reference(_bars(list(range(113, 100, -1))))
    assert result["signal"] == "RISK_CONTROL"
    assert result["streak_is_exact"] is False
    assert result["first_below_date"] is None
    assert "至少" in result["reason"]


def test_two_sources_freshness_conflict_and_history_gap():
    bars = _bars([100] * 70 + [90, 89])
    settings = Sma10Settings(history_sessions=60)
    target = date.fromisoformat(bars[-1]["date"])
    valid = assess_sources("GOOGL", target, _sources(bars), settings)
    assert valid["quality"] == "VERIFIED"
    assert valid["signal"] == "REDUCE_CANDIDATE"
    assert valid["comparison_sessions"] == 69
    one = assess_sources("GOOGL", target, {"yahoo": _sources(bars)["yahoo"]}, settings)
    assert one["quality"] == "SINGLE_SOURCE" and one["signal"] == "SIGNAL_UNAVAILABLE"
    stale = assess_sources("GOOGL", target + timedelta(days=1), _sources(bars), settings)
    assert stale["quality"] == "STALE_DATA" and stale["signal"] == "SIGNAL_UNAVAILABLE"
    changed = _sources(bars)
    changed["nasdaq"]["bars"][-1]["close"] += 0.01
    assert assess_sources("GOOGL", target, changed, settings)["quality"] == "VERIFIED"
    changed = _sources(bars)
    changed["nasdaq"]["bars"][-1]["close"] += 0.02
    conflict = assess_sources("GOOGL", target, changed, settings)
    assert conflict["quality"] == "SOURCE_CONFLICT" and conflict["signal"] == "SIGNAL_UNAVAILABLE"
    assert conflict["comparison_basis_review"] is False
    missing = _sources(bars)
    del missing["yahoo"]["bars"][-5]
    gap = assess_sources("GOOGL", target, missing, settings)
    assert gap["quality"] == "INSUFFICIENT_HISTORY" and gap["signal"] == "SIGNAL_UNAVAILABLE"


@pytest.mark.parametrize("other_close, gap, review", [(99.50, 0.5, False), (99.49, 0.51, True)])
def test_dual_source_ma_gap_labels_a_basis_review_without_permitting_a_conflict(other_close, gap, review):
    sources = _sources(_bars([100.0] * 69))
    sources["nasdaq"]["bars"] = _bars([other_close] * 69)
    result = assess_sources("GOOGL", date(2026, 12, 3), sources, Sma10Settings())
    assert result["comparison_sma_gap_pct"] == gap
    assert result["comparison_basis_review"] is review
    assert result["comparison_sma10"] == [
        {"source": "yahoo", "basis": "SPLIT_ADJUSTED", "average": 100.0},
        {"source": "nasdaq", "basis": "UNKNOWN", "average": other_close},
    ]
    assert (result["quality"], result["signal"]) == ("SOURCE_CONFLICT", "SIGNAL_UNAVAILABLE")
    assert ("口徑待核對" in result["reason"]) is review
    assert "sma10" not in result and "consecutive_on_above_days" not in result


def test_yahoo_float_tail_does_not_turn_equal_closes_into_two_breaks():
    closes = [100.02] * 61 + [100.01, 100.03] * 4 + [100.02, 100.02]
    sources = _sources(_bars(closes))
    for bar in sources["yahoo"]["bars"]:
        bar["close"] = struct.unpack("!f", struct.pack("!f", bar["close"]))[0]
    result = assess_sources("GOOGL", date(2026, 12, 3), sources, Sma10Settings())
    assert (result["quality"], result["signal"], result["consecutive_below_days"]) == ("VERIFIED", "ABOVE_OR_ON", 0)
    assert result["close"] == result["sma10"] == 100.02
    assert sources["yahoo"]["bars"][-1]["close"] != 100.02

    sources = _sources(_bars([100] * 70 + [99.99, 99.99]))
    for bar in sources["nasdaq"]["bars"][-2:]:
        bar["close"] = 100.0
    conflict = assess_sources("GOOGL", date(2026, 12, 3), sources, Sma10Settings())
    assert conflict["quality"] == "SOURCE_CONFLICT"
    assert conflict["signal"] == "SIGNAL_UNAVAILABLE"
    assert "跌破" in conflict["reason"]


def test_retry_refreshes_conflicting_ticker_without_refetching_verified_ticker(tmp_path, monkeypatch):
    import stock_daily_research.sma10 as monitor
    at = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    bars = _bars([100] * 70)
    calls = []
    needs_correction = True

    def fetch(source, symbol, target, valid_from):
        calls.append((source, symbol))
        payload = _sources([dict(bar) for bar in bars])[source]
        if needs_correction and (source, symbol) == ("nasdaq", "GOOGL"):
            payload["bars"][-1]["close"] = 101
        return payload

    monkeypatch.setattr(monitor, "_fetch", fetch)
    tickers = [TickerConfig("GOOGL", "Alphabet"), TickerConfig("TSLA", "Tesla")]
    settings = Sma10Settings(enabled=True, symbols=("GOOGL", "TSLA"))
    conn = init_db(tmp_path / "conflict.sqlite3")
    first = build_sma10_monitor(conn, tickers, settings, at.date(), at, online=True,
                                current_report=True, clock=lambda: at)
    assert [row["quality"] for row in first["rows"]] == ["SOURCE_CONFLICT", "VERIFIED"]
    calls.clear()
    needs_correction = False
    later = at + timedelta(minutes=30)
    retry = build_sma10_monitor(conn, tickers, settings, later.date(), later, online=True,
                                current_report=True, clock=lambda: later)
    assert sorted(calls) == [("nasdaq", "GOOGL"), ("yahoo", "GOOGL")]
    assert retry["status"] == "SUCCESS"
    conn.close()


def test_split_does_not_mix_price_scales():
    bars = _bars([100] * 75)
    target = date.fromisoformat(bars[-1]["date"])
    settings = Sma10Settings(history_sessions=60)
    sources = _sources(bars)
    sources["yahoo"]["splits"] = [{"date": bars[-5]["date"], "numerator": 4, "denominator": 1}]
    blocked = assess_sources("CRWD", target, sources, settings)
    assert blocked["quality"] == "CORPORATE_ACTION_UNRESOLVED"
    assert blocked["signal"] == "SIGNAL_UNAVAILABLE"
    sources["yahoo"]["splits"][0]["date"] = bars[-15]["date"]
    after = assess_sources("CRWD", target, sources, settings)
    assert after["quality"] == "VERIFIED"
    assert after["history_sessions"] == 15


def test_alpha_and_nasdaq_can_verify_when_yahoo_is_unavailable():
    bars = _bars([100] * 70 + [90, 89])
    target = date.fromisoformat(bars[-1]["date"])
    source = _sources(bars)
    alpha = {"source": "alpha_vantage", "bars": bars, "splits": [], "basis": "RAW",
             "identity_verified": True, "corporate_actions_known": True}
    result = assess_sources("GOOGL", target, {"alpha_vantage": alpha, "nasdaq": source["nasdaq"]}, Sma10Settings())
    assert result["quality"] == "VERIFIED"
    assert result["price_basis"] == "RAW"
    assert result["signal"] == "REDUCE_CANDIDATE"
    unresolved = assess_sources("GOOGL", target, {"alpha_vantage": {**alpha, "corporate_actions_known": False},
                                                  "nasdaq": source["nasdaq"]}, Sma10Settings())
    assert unresolved["quality"] == "SINGLE_SOURCE" and unresolved["signal"] == "SIGNAL_UNAVAILABLE"


def test_monitor_fails_over_to_alpha_and_nasdaq_with_split_evidence(tmp_path: Path, monkeypatch):
    import stock_daily_research.sma10 as monitor
    now = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    target = date(2026, 12, 3)
    bars = _bars([100] * 70 + [90, 89], end=target)
    payloads = _sources(bars)
    calls = []
    def fake_fetch(source, symbol, target, valid_from, *, require_splits=False):
        calls.append((source, require_splits))
        if source == "yahoo":
            return {"source": source, "error": "NETWORK_UNAVAILABLE", "bars": []}
        if source == "nasdaq":
            return dict(payloads[source])
        return {"source": source, "bars": bars, "basis": "RAW", "splits": [],
                "identity_verified": True, "corporate_actions_known": require_splits}
    monkeypatch.setattr(monitor, "_fetch", fake_fetch)
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-key")
    conn = init_db(tmp_path / "fallback.sqlite3")
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",), priority_symbols=("GOOGL",),
                             alpha_vantage_enabled=True)
    result = build_sma10_monitor(conn, [TickerConfig("GOOGL", "Alphabet")], settings, now.date(), now,
                                 online=True, current_report=True, clock=lambda: now)
    assert ("alpha_vantage", True) in calls
    assert result["status"] == "SUCCESS" and result["rows"][0]["quality"] == "VERIFIED"
    assert conn.execute("SELECT COUNT(*) FROM sma10_alpha_quota").fetchone()[0] == 2
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY")
    calls.clear()
    later = now + timedelta(minutes=1)
    replayed = build_sma10_monitor(conn, [TickerConfig("GOOGL", "Alphabet")], settings, later.date(), later,
                                   online=False, current_report=True, clock=lambda: later)
    assert not calls and replayed["status"] == "REUSED"
    assert replayed["rows"][0]["signal"] == "REDUCE_CANDIDATE"
    conn.close()


def test_alpha_provider_checks_split_metadata_without_exposing_key(monkeypatch):
    import stock_daily_research.sma10_provider as provider
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "secret-test-key")
    bars = _bars([100] * 12)
    requests_seen = []
    def response(url, params, *, max_retries=2):
        requests_seen.append((params["function"], max_retries))
        if params["function"] == "SPLITS":
            return {"symbol": "GOOGL", "data": [{"effective_date": "2026-01-02", "split_factor": "2.0"}]}
        return {"Meta Data": {"2. Symbol": "GOOGL"}, "Time Series (Daily)": {
            bar["date"]: {"1. open": bar["open"], "2. high": bar["high"], "3. low": bar["low"],
                          "4. close": bar["close"], "5. volume": bar["volume"]} for bar in bars}}
    monkeypatch.setattr(provider, "_request_json", response)
    result = provider.fetch_alpha_vantage("GOOGL", date(2026, 12, 3), require_splits=True)
    assert requests_seen == [("TIME_SERIES_DAILY", 0), ("SPLITS", 0)]
    assert result["corporate_actions_known"] and result["splits"][0]["numerator"] == 2
    assert "secret-test-key" not in json.dumps(result)


def test_rate_limit_and_permanent_denial_do_not_retry_or_leak_credentials(monkeypatch):
    import stock_daily_research.sma10_provider as provider
    calls = []
    class Response:
        status_code = 429
    def get(url, **kwargs):
        calls.append(url)
        return Response()
    monkeypatch.setattr(provider.requests, "get", get)
    with pytest.raises(provider.Sma10SourceError, match="RATE_LIMIT") as error:
        provider._request_json("https://example.invalid", {"apikey": "secret-key"}, max_retries=0)
    assert len(calls) == 1 and "secret-key" not in str(error.value)
    Response.status_code = 403
    calls.clear()
    with pytest.raises(provider.Sma10SourceError, match="HTTP_403"):
        provider._request_json("https://example.invalid", {}, max_retries=2)
    assert len(calls) == 1


def test_alpha_budget_is_shared_across_connections_and_utc_days(tmp_path: Path):
    db = tmp_path / "quota.sqlite3"
    first = init_db(db)
    second = init_db(db)
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    assert _reserve_alpha_quota(first, "GOOGL", now, 19)
    assert not _reserve_alpha_quota(second, "TSLA", now, 2)
    assert _reserve_alpha_quota(second, "TSLA", now, 1)
    assert not _reserve_alpha_quota(first, "SPCX", now, 1)
    assert _reserve_alpha_quota(first, "SPCX", now + timedelta(days=1), 1)
    first.close()
    second.close()


def test_stability_uses_five_sessions_and_does_not_hide_latest_degraded_run(tmp_path: Path):
    conn = init_db(tmp_path / "stability.sqlite3")
    now = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",), priority_symbols=("GOOGL",))
    payload = json.dumps({"rows": [{"symbol": "GOOGL"}], "priority_symbols": ["GOOGL"],
                          "live_session": True, "history_covered_count": 1,
                          "rule_version": "sma10-reduction-v1", "settings": {
                              "near_pct": 2.0, "tolerance_usd": 0.01, "history_sessions": 60}})
    days = ["2026-12-03", "2026-12-02", "2026-12-01", "2026-11-30", "2026-11-27"]
    for index, day in enumerate(days):
        conn.execute("INSERT INTO sma10_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (str(index), day, day, (now - timedelta(minutes=2)).isoformat(), "SUCCESS", 1, 1, payload))
    result = _stability(conn, date(2026, 12, 3), settings, now)
    assert result["complete"] and result["passed_sessions"] == 5
    assert [entry["date"] for entry in result["sessions"]] == days
    historical = json.loads(payload)
    historical["live_session"] = False
    conn.execute("INSERT INTO sma10_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ("backfill", days[1], days[1], (now - timedelta(seconds=30)).isoformat(),
                  "DEGRADED", 1, 0, json.dumps(historical)))
    assert _stability(conn, date(2026, 12, 3), settings, now)["complete"]
    conn.execute("INSERT INTO sma10_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ("later", days[1], days[1], (now - timedelta(minutes=1)).isoformat(), "DEGRADED", 1, 0, payload))
    result = _stability(conn, date(2026, 12, 3), settings, now)
    assert not result["complete"] and result["passed_sessions"] == 4
    conn.close()


def test_spcx_old_etf_dates_are_not_space_x_history():
    raw = [{"date": "2026-04-06", "close": 20}, {"date": "2026-06-12", "close": 100}]
    clean = _normalize_rows(raw, date(2026, 12, 3), valid_from=date(2026, 6, 12))
    assert [row["date"] for row in clean] == ["2026-06-12"]
    unavailable = assess_sources("SPCX", date(2026, 4, 6), {}, Sma10Settings(), valid_from=date(2026, 6, 12))
    assert unavailable["quality"] == "IDENTITY_UNVERIFIED"
    bars = _bars([100] * 70)
    sources = _sources(bars)
    sources["alpha_vantage"] = {**sources.pop("yahoo"), "source": "alpha_vantage"}
    unavailable = assess_sources("SPCX", date(2026, 12, 3), sources, Sma10Settings(),
                                 valid_from=date(2026, 6, 12))
    assert unavailable["quality"] == "IDENTITY_UNVERIFIED"
    assert unavailable["signal"] == "SIGNAL_UNAVAILABLE"


def test_observations_preserve_revisions_cache_cutoff_and_backup(tmp_path: Path):
    db = tmp_path / "research.sqlite3"
    conn = init_db(db)
    target = date(2026, 12, 3)
    bars = _bars([100] * 12)
    payload = _sources(bars)["yahoo"]
    first = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    _save_fetch(conn, "us:GOOGL", target, "yahoo", first, payload)
    _save_fetch(conn, "us:GOOGL", target, "yahoo", first + timedelta(minutes=1), payload)
    assert conn.execute("SELECT COUNT(*) FROM sma10_price_observations").fetchone()[0] == 12
    revised = _sources(bars)["yahoo"]
    revised["bars"][-1]["close"] = 99
    _save_fetch(conn, "us:GOOGL", target, "yahoo", first + timedelta(hours=1), revised)
    assert conn.execute("SELECT COUNT(*) FROM sma10_price_observations").fetchone()[0] == 13
    old = _cached_fetch(conn, "us:GOOGL", target, "yahoo", first + timedelta(minutes=30), offline=True)
    assert old["bars"][-1]["close"] == 100
    later = _cached_fetch(conn, "us:GOOGL", target, "yahoo", first + timedelta(hours=2), offline=True)
    assert later["bars"][-1]["close"] == 99
    conn.commit()
    backup = backup_database(conn, tmp_path / "backup.sqlite3")
    with sqlite3.connect(backup) as restored:
        assert restored.execute("SELECT COUNT(*) FROM sma10_price_observations").fetchone()[0] == 13
    with pytest.raises(FileExistsError):
        backup_database(conn, backup)
    conn.close()
    conn = init_db(db)
    assert conn.execute("SELECT COUNT(*) FROM sma10_price_observations").fetchone()[0] == 13
    conn.close()


def test_stale_source_is_retried_online_and_retains_original_date_offline(tmp_path: Path):
    conn = init_db(tmp_path / "stale.sqlite3")
    target = date(2026, 12, 3)
    stale_bars = _bars([100] * 12, end=date(2026, 12, 2))
    at = datetime(2026, 12, 4, 0, tzinfo=timezone.utc)
    _save_fetch(conn, "us:GOOGL", target, "yahoo", at, _sources(stale_bars)["yahoo"])
    assert _cached_fetch(conn, "us:GOOGL", target, "yahoo", at + timedelta(minutes=1), offline=False) is None
    cached = _cached_fetch(conn, "us:GOOGL", target, "yahoo", at + timedelta(minutes=1), offline=True)
    result = assess_sources("GOOGL", target, {"yahoo": cached}, Sma10Settings())
    assert result["quality"] == "STALE_DATA"
    assert result["as_of_date"] == "2026-12-02"
    assert result["signal"] == "SIGNAL_UNAVAILABLE"
    conn.close()


def test_new_source_anomalies_are_not_hidden_by_old_good_cache(tmp_path: Path):
    conn = init_db(tmp_path / "anomaly.sqlite3")
    target = date(2026, 12, 3)
    at = datetime(2026, 12, 4, tzinfo=timezone.utc)
    sources = _sources(_bars([100] * 70))
    _save_fetch(conn, "us:GOOGL", target, "yahoo", at, sources["yahoo"])
    failure = {"source": "yahoo", "error": "IDENTITY_UNVERIFIED", "bars": []}
    _save_fetch(conn, "us:GOOGL", target, "yahoo", at + timedelta(minutes=1), failure)
    assert _cached_fetch(conn, "us:GOOGL", target, "yahoo", at + timedelta(minutes=2), offline=False) is None
    latest = _cached_fetch(conn, "us:GOOGL", target, "yahoo", at + timedelta(minutes=2), offline=True)
    assert latest["error"] == "IDENTITY_UNVERIFIED"
    sources["yahoo"] = latest
    assert assess_sources("GOOGL", target, sources, Sma10Settings())["signal"] == "SIGNAL_UNAVAILABLE"
    conn.close()


def test_scheduler_records_monitor_failure_separately_from_publication(tmp_path: Path, monkeypatch):
    import scripts.run_daily_resilient as scheduled
    monkeypatch.setattr(scheduled, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(scheduled, "STATUS_PATH", tmp_path / "logs" / "status.json")
    monkeypatch.setattr(scheduled, "REPORTS_DIR", tmp_path / "reports")
    report_date = date(2026, 12, 4)
    directory = tmp_path / "reports" / "2026" / "12"
    directory.mkdir(parents=True)
    monitor = directory / "2026-12-04-sma10.json"
    monitor.write_text(json.dumps({"report_date": "2026-12-04", "status": "FAILED"}), encoding="utf-8")
    scheduled._write_status(report_date, "success", "degraded", "其他市場報表已發布")
    status = json.loads((tmp_path / "logs" / "status.json").read_text())
    assert status["state"] == "success" and status["sma10_data_status"] == "FAILED"
    monitor.write_text(json.dumps({"report_date": "2026-12-04", "status": "SUCCESS"}), encoding="utf-8")
    scheduled._write_status(report_date, "success", "unavailable", "資料不可用")
    status = json.loads((tmp_path / "logs" / "status.json").read_text())
    assert status["sma10_data_status"] == "FAILED"


def test_event_dedup_and_local_monitor_offline_reuse(tmp_path: Path, monkeypatch):
    import stock_daily_research.sma10 as monitor
    conn = init_db(tmp_path / "monitor.sqlite3")
    now = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    target = latest_completed_session_day("us", now)
    assert target == date(2026, 12, 3)
    bars = _bars([100] * 70 + [90, 89], end=target)
    payloads = _sources(bars)
    monkeypatch.setattr(monitor, "_fetch", lambda source, symbol, target, valid_from: dict(payloads[source]))
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",), priority_symbols=("GOOGL",))
    tickers = [TickerConfig("GOOGL", "Alphabet Inc.")]
    first = build_sma10_monitor(conn, tickers, settings, now.date(), now, online=True, current_report=True, clock=lambda: now)
    assert first["status"] == "SUCCESS"
    assert first["rows"][0]["is_new_event"] is True
    assert first["rows"][0]["event_on_target_date"] is True
    monkeypatch.setattr(monitor, "_fetch", lambda *args: pytest.fail("offline must not fetch"))
    later = now + timedelta(minutes=1)
    second = build_sma10_monitor(conn, tickers, settings, later.date(), later, online=False, current_report=True, clock=lambda: later)
    assert second["status"] == "REUSED"
    assert second["rows"][0]["is_new_event"] is False
    assert second["rows"][0]["event_on_target_date"] is True
    assert conn.execute("SELECT COUNT(*) FROM sma10_signal_episodes").fetchone()[0] == 1
    corrected = {"signal": "REDUCE_CANDIDATE", "first_below_date": bars[-3]["date"]}
    assert not _record_episode(conn, monitor._instrument(tickers[0])[0], corrected, target, now, allow_new=True)
    conn.close()


def test_short_verified_history_does_not_pass_60_session_acceptance(tmp_path: Path, monkeypatch):
    import stock_daily_research.sma10 as monitor
    conn = init_db(tmp_path / "short.sqlite3")
    now = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    target = latest_completed_session_day("us", now)
    sources = _sources(_bars([100] * 20, end=target))
    monkeypatch.setattr(monitor, "_fetch", lambda source, symbol, target, valid_from: dict(sources[source]))
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",), priority_symbols=("GOOGL",))
    result = build_sma10_monitor(conn, [TickerConfig("GOOGL", "Alphabet Inc.")], settings,
                                 now.date(), now, online=True, current_report=True, clock=lambda: now)
    assert result["rows"][0]["quality"] == "VERIFIED"
    assert result["history_covered_count"] == 0
    assert result["status"] == "DEGRADED"
    assert result["stability"]["passed_sessions"] == 0
    conn.close()


def test_shorter_signal_window_still_verifies_sixty_closes(tmp_path: Path, monkeypatch):
    import stock_daily_research.sma10 as monitor
    at = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    bars = _bars(list(range(200, 130, -1)))
    payloads = _sources(bars)
    monkeypatch.setattr(monitor, "_fetch", lambda source, *args: dict(payloads[source]))
    conn = init_db(tmp_path / "coverage.sqlite3")
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",), history_sessions=30)
    result = build_sma10_monitor(conn, [TickerConfig("GOOGL", "Alphabet")], settings, at.date(), at,
                                 online=True, current_report=True, clock=lambda: at)
    row = result["rows"][0]
    assert result["status"] == "SUCCESS" and result["history_covered_count"] == 1
    assert row["comparison_sessions"] == 60
    assert row["consecutive_below_days"] == 30 and row["streak_is_exact"] is False
    conn.close()


def test_historical_replay_cannot_see_later_event_or_run(tmp_path: Path):
    from zoneinfo import ZoneInfo
    from stock_daily_research.sma10 import _instrument

    zone = ZoneInfo("Asia/Taipei")
    cutoff = datetime(2026, 12, 4, 23, 59, 59, tzinfo=zone)
    later = cutoff + timedelta(seconds=2)
    target = date(2026, 12, 3)
    bars = _bars([100] * 70 + [95, 94])
    ticker = TickerConfig("GOOGL", "Alphabet")
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",))
    conn = init_db(tmp_path / "as-of.sqlite3")
    for source, payload in _sources(bars).items():
        _save_fetch(conn, _instrument(ticker)[0], target, source, cutoff - timedelta(minutes=1), payload)
    conn.commit()
    live = build_sma10_monitor(conn, [ticker], settings, later.date(), later,
                               online=False, current_report=True, clock=lambda: later)
    assert live["rows"][0]["event_on_target_date"] is True
    historical = build_sma10_monitor(conn, [ticker], settings, cutoff.date(), cutoff,
                                     online=False, current_report=False, clock=lambda: later)
    assert historical["status"] == "SUCCESS"
    assert historical["rows"][0]["signal"] == "REDUCE_CANDIDATE"
    assert historical["rows"][0]["event_on_target_date"] is False
    conn.close()


def test_priority_ranking_does_not_depend_on_sma10(tmp_path: Path):
    instant = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
    ticker = TickerConfig("GOOGL", "Alphabet Inc.")
    metrics = {"last_close": 100, "sma_10": 95, "sma_20": 90, "sma_60": 80,
               "sma_120": 70, "technical_history_version": 4,
               "price_basis": "completed_daily_close", "price_history_as_of_date": "2026-12-03"}
    valuation = ValuationSnapshot("GOOGL", date(2026, 12, 3), "test", metrics, instant)
    item = TickerReport(ticker, [], [], valuation, None)
    other = replace(item, valuation=replace(valuation, metrics={**metrics, "sma_10": 150}))
    assert right_side_score(item) == right_side_score(other)
    base = DailyReport(date(2026, 12, 4), instant, [item], sma10_monitor={
        "status": "SUCCESS", "target_date": "2026-12-03", "requested_count": 1,
        "verified_count": 1, "priority_symbols": ["GOOGL"], "rows": [{"symbol": "GOOGL",
        "reason": "連續兩日跌破", "signal": "REDUCE_CANDIDATE", "quality": "VERIFIED", "as_of_date": "2026-12-03"}]})
    changed = replace(base, ticker_reports=[other], sma10_monitor={**base.sma10_monitor,
        "rows": [{"symbol": "GOOGL", "reason": "未跌破", "signal": "ABOVE_OR_ON", "quality": "VERIFIED"}]})
    assert sma10_priority_view(base) == sma10_priority_view(changed)
    assert right_side_check(item) == right_side_check(other)
    assert right_side_execution_plan(base, item) == right_side_execution_plan(changed, other)
    paths = write_report(base, tmp_path)
    html = paths.html.read_text(encoding="utf-8")
    assert "既有右側加碼分析" in html and "10MA 減碼參考" in html
    exported = json.loads(paths.html.with_name("2026-12-04-sma10.json").read_text())
    assert exported["rows"][0]["signal"] == "REDUCE_CANDIDATE"
    assert [check["key"] for check in exported["priority_right_side"][0]["pathway_checks"]] == ["breakout", "pullback"]
    assert paths.html.with_name("2026-12-04-sma10.csv").is_file()


def test_report_suppresses_stale_or_unverified_10ma_even_if_fields_are_present(tmp_path: Path):
    instant = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
    item = TickerReport(TickerConfig("GOOGL", "Alphabet"), [], [], None, None)
    monitor = {"status": "SUCCESS", "report_date": "2026-12-04", "target_date": "2026-12-02",
               "requested_count": 1, "verified_count": 1, "priority_symbols": ["GOOGL"],
               "history_covered_count": 1, "current_close_count": 1,
               "rows": [{"symbol": "GOOGL", "quality": "VERIFIED", "signal": "REDUCE_CANDIDATE",
                         "reason": "舊訊號", "close": 90, "sma10": 100, "deviation_pct": -10,
                         "consecutive_below_days": 2, "event_on_target_date": True, "comparison_sessions": 69}]}
    report = DailyReport(date(2026, 12, 4), instant, [item], sma10_monitor=monitor)
    view = sma10_monitor_view(report)
    assert view["status"] == "FAILED" and view["verified_count"] == 0
    assert view["rows"][0]["signal"] == "SIGNAL_UNAVAILABLE"
    assert "sma10" not in view["rows"][0]
    paths = write_report(report, tmp_path)
    saved = json.loads(paths.html.with_name("2026-12-04-sma10.json").read_text())
    assert saved["status"] == "FAILED" and "sma10" not in saved["rows"][0]
    assert saved["history_covered_count"] == saved["current_close_count"] == 0
    assert saved["rows"][0]["event_on_target_date"] is False
    assert "consecutive_below_days" not in saved["rows"][0]
    bad_row = {**monitor["rows"][0], "as_of_date": "2026-12-02"}
    supposedly_fresh = replace(report, sma10_monitor={**monitor, "target_date": "2026-12-03", "rows": [bad_row]})
    view = sma10_monitor_view(supposedly_fresh)
    assert view["status"] == "FAILED" and view["rows"][0]["quality"] == "STALE_DATA"
    assert "sma10" not in view["rows"][0]


@pytest.mark.parametrize("new_status", ["FAILED", "DISABLED"])
def test_same_day_fallback_replaces_signal_exports_and_validation_checks_them(tmp_path, monkeypatch, new_status):
    import scripts.run_daily_resilient as scheduled
    monkeypatch.setattr(scheduled, "REPORTS_DIR", tmp_path)
    instant = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
    item = TickerReport(TickerConfig("GOOGL", "Alphabet"), [], [], None, None)
    monitor = {"status": "SUCCESS", "target_date": "2026-12-03", "requested_count": 1,
               "rows": [{"symbol": "GOOGL", "quality": "VERIFIED", "as_of_date": "2026-12-03",
                         "signal": "REDUCE_CANDIDATE", "reason": "連續兩日跌破"}]}
    report = DailyReport(instant.date(), instant, [item], sma10_monitor=monitor)
    paths = write_report(report, tmp_path)
    json_path = paths.html.with_name("2026-12-04-sma10.json")
    csv_path = paths.html.with_name("2026-12-04-sma10.csv")
    old_csv = csv_path.read_text(encoding="utf-8")
    assert list(csv.DictReader(old_csv.splitlines()))[0]["signal"] == "REDUCE_CANDIDATE"
    if new_status == "FAILED":
        scheduled._publish_unavailable_report(report.report_date, "測試來源故障")
    else:
        write_report(replace(report, sma10_monitor={}), tmp_path)
    assert json.loads(json_path.read_text(encoding="utf-8"))["status"] == new_status
    assert list(csv.DictReader(csv_path.read_text(encoding="utf-8").splitlines())) == []
    validate_report_paths(paths, report.report_date)
    csv_path.write_text(old_csv, encoding="utf-8")
    with pytest.raises(RuntimeError, match="Daily 日記產物檢查失敗"):
        validate_report_paths(paths, report.report_date)


def test_reusing_identical_10ma_does_not_invalidate_daily_review():
    at = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    item = TickerReport(TickerConfig("GOOGL", "Alphabet"), [], [], None, None)
    first = DailyReport(date(2026, 12, 4), at, [item], sma10_monitor={"status": "SUCCESS", "run_id": "a",
        "rows": [{"symbol": "GOOGL", "close": 100, "is_new_event": True, "retrieved_at": at.isoformat()}]})
    repeated = replace(first, sma10_monitor={"status": "REUSED", "run_id": "b",
        "rows": [{"symbol": "GOOGL", "close": 100, "is_new_event": False,
                  "retrieved_at": (at + timedelta(minutes=5)).isoformat()}]})
    assert _evidence_fingerprint(first) == _evidence_fingerprint(repeated)
    changed = replace(repeated, sma10_monitor={**repeated.sma10_monitor,
        "rows": [{"symbol": "GOOGL", "close": 101, "is_new_event": False}]})
    assert _evidence_fingerprint(first) != _evidence_fingerprint(changed)


def test_close_during_fetch_cannot_emit_previous_session_signal(tmp_path: Path, monkeypatch):
    import stock_daily_research.sma10 as monitor
    from zoneinfo import ZoneInfo
    before = datetime(2026, 12, 5, 4, 59, 59, tzinfo=ZoneInfo("Asia/Taipei"))
    after = before + timedelta(seconds=2)
    old_target = date(2026, 12, 3)
    bars = _bars([100] * 70 + [90, 89], end=old_target)
    payloads = _sources(bars)
    monkeypatch.setattr(monitor, "_fetch", lambda source, symbol, target, valid_from: dict(payloads[source]))
    conn = init_db(tmp_path / "close-crossing.sqlite3")
    settings = Sma10Settings(enabled=True, symbols=("GOOGL",), priority_symbols=("GOOGL",))
    result = build_sma10_monitor(conn, [TickerConfig("GOOGL", "Alphabet")], settings,
        before.date(), before, online=True, current_report=True, clock=lambda: after)
    assert result["target_date"] == "2026-12-04"
    assert result["rows"][0]["quality"] == "STALE_DATA"
    assert result["rows"][0]["signal"] == "SIGNAL_UNAVAILABLE"
    assert conn.execute("SELECT COUNT(*) FROM sma10_signal_episodes").fetchone()[0] == 0
    conn.close()


def test_config_accepts_priority_subset_and_rejects_wrong_market(tmp_path: Path):
    config = tmp_path / "watchlist.yaml"
    config.write_text("""settings:
  sma10:
    enabled: true
    symbols: [googl]
    priority_symbols: [GOOGL]
tickers:
  - symbol: GOOGL
    company_name: Alphabet
""", encoding="utf-8")
    assert load_config(config).settings.sma10.priority_symbols == ("GOOGL",)
    config.write_text(config.read_text().replace("  - symbol: GOOGL", "  - symbol: GOOGL\n    market: twse"), encoding="utf-8")
    with pytest.raises(ValueError, match="USD US ticker"):
        load_config(config)


@pytest.mark.parametrize("last", [60, 140])
def test_equal_or_greater_forty_percent_jump_pauses_even_when_sources_agree(last):
    bars = _bars([100] * 70 + [last])
    row = assess_sources("AAOI", date(2026,12,3), _sources(bars), Sma10Settings())
    assert row["quality"] == "CORPORATE_ACTION_UNRESOLVED"
    assert row["signal"] == "SIGNAL_UNAVAILABLE" and not row["is_new_event"]
