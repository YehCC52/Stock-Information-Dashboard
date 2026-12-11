from __future__ import annotations

import importlib.util
import re
import socket
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from stock_daily_research.config import load_config
from stock_daily_research.models import DailyReport, EarningsDate, TickerReport, ValuationSnapshot
from stock_daily_research.report import write_report


def _load_script(tmp_path=None):
    path = Path(__file__).parents[1] / "scripts" / "run_daily_resilient.py"
    spec = importlib.util.spec_from_file_location("run_daily_resilient_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if tmp_path is not None:
        module.REPORTS_DIR = tmp_path / "reports"
        module.LOG_DIR = tmp_path / "logs"
        module.LOCK_PATH = module.LOG_DIR / "daily-run.lock"
        module.STATUS_PATH = module.LOG_DIR / "daily-run-status.json"
        module._refresh_calendars = lambda *_args, **_kwargs: None
    return module


def test_early_login_success_is_refreshed_at_morning_window(tmp_path, monkeypatch):
    module = _load_script(tmp_path)
    class Clock(datetime):
        hour_now = 2
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 5, cls.hour_now, 0, tzinfo=tz)
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(module, "_recent_missing_report_dates", lambda _date: [])
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: True)
    monkeypatch.setattr(module, "_refresh_is_degraded", lambda _date: False)
    calls = []
    def run_once(*args, **kwargs):
        calls.append(Clock.hour_now)
        return "full"
    monkeypatch.setattr(module, "_run_once", run_once)
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py"])
    assert module.main() == 0
    Clock.hour_now = 3
    assert module.main() == 0
    Clock.hour_now = 8
    assert module.main() == 0
    Clock.hour_now = 9
    assert module.main() == 0
    assert calls == [2, 8]


def test_morning_completion_rejects_missing_naive_or_future_status_time(monkeypatch):
    module = _load_script()
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 5, 9, 0, tzinfo=tz)
    monkeypatch.setattr(module, "datetime", Clock)
    for stamp in (None, "bad", "2026-11-05T08:30:00", "2026-11-05T10:00:00+08:00", "2026-11-05T07:30:00+08:00"):
        assert not module._completed_for_morning_window({"updated_at": stamp}, date(2026, 11, 5))
    assert module._completed_for_morning_window({"updated_at": "2026-11-05T00:30:00+00:00"}, date(2026, 11, 5))


def test_stale_full_status_cannot_hide_a_new_degraded_report(tmp_path, monkeypatch):
    module = _load_script(tmp_path)
    module.REPORTS_DIR = tmp_path / "reports"
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    when = date(2026, 11, 6)
    paths = module._report_paths(when)
    paths.html.parent.mkdir(parents=True)
    paths.html.write_text("<html>Yahoo Finance 連線或暫時限流</html>", encoding="utf-8")
    assert module._refresh_is_degraded(when) is True
    # A manual CLI rerun may replace HTML without changing scheduler status.
    monkeypatch.setattr(module, "_read_status", lambda: {
        "report_date": when.isoformat(), "state": "success", "mode": "full"})
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: True)
    monkeypatch.setattr(module, "_completed_for_morning_window", lambda *_args: True)
    calls = []
    statuses = []
    def run_once(_date, *, offline, timeout_seconds):
        calls.append(offline)
        return "full"
    monkeypatch.setattr(module, "_run_once", run_once)
    monkeypatch.setattr(module, "_write_status", lambda _date, state, mode, _message: statuses.append((state, mode)))
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--date", when.isoformat()])
    assert module.main() == 0
    assert calls == [False]
    assert statuses == [("success", "full")]


def test_core_provider_warning_marks_report_as_degraded(tmp_path: Path) -> None:
    module = _load_script(tmp_path)
    module.REPORTS_DIR = tmp_path
    report_date = date(2026, 9, 28)
    paths = module._report_paths(report_date)
    paths.html.parent.mkdir(parents=True)
    paths.html.write_text(
        "<html>Yahoo Finance 連線或暫時限流</html>",
        encoding="utf-8",
    )

    assert module._refresh_is_degraded(report_date) is True


def test_unresolved_news_redirect_does_not_trigger_provider_retry(tmp_path: Path) -> None:
    module = _load_script(tmp_path)
    module.REPORTS_DIR = tmp_path
    report_date = date(2026, 9, 28)
    paths = module._report_paths(report_date)
    paths.html.parent.mkdir(parents=True)
    paths.html.write_text(
        "<html>Google News RSS 重新導向未解析，請確認原始來源</html>",
        encoding="utf-8",
    )

    assert module._refresh_is_degraded(report_date) is False
    assert module._historical_news_needs_refresh(report_date) is False

    paths.html.write_text(
        "<html>Google News RSS DNS 解析失敗；略過其餘新聞來源。</html>",
        encoding="utf-8",
    )

    assert module._refresh_is_degraded(report_date) is True
    assert module._historical_news_needs_refresh(report_date) is True


def test_recent_missing_reports_are_returned_oldest_first(monkeypatch) -> None:
    module = _load_script()
    anchor = date(2026, 9, 30)
    valid = {date(2026, 9, 28)}
    monkeypatch.setattr(module, "_artifacts_valid", lambda candidate: candidate in valid)
    monkeypatch.setattr(module, "_historical_news_needs_refresh", lambda _candidate: False)

    assert module._recent_missing_report_dates(anchor, lookback_days=3) == [
        date(2026, 9, 27),
        date(2026, 9, 29),
    ]


def test_recent_missing_reports_include_weekends(monkeypatch) -> None:
    module = _load_script()
    monkeypatch.setattr(module, "_artifacts_valid", lambda _candidate: False)
    monkeypatch.setattr(module, "_historical_news_needs_refresh", lambda _candidate: False)

    assert module._recent_missing_report_dates(date(2026, 10, 5), lookback_days=3) == [
        date(2026, 10, 2),
        date(2026, 10, 3),
        date(2026, 10, 4),
    ]


def test_recent_degraded_news_report_is_retried(monkeypatch) -> None:
    module = _load_script()
    degraded = date(2026, 10, 4)
    monkeypatch.setattr(module, "_artifacts_valid", lambda _candidate: True)
    monkeypatch.setattr(
        module,
        "_historical_news_needs_refresh",
        lambda candidate: candidate == degraded,
    )

    assert module._recent_missing_report_dates(date(2026, 10, 5), lookback_days=2) == [
        degraded,
    ]


def test_automatic_weekend_run_still_generates_report(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script(tmp_path)

    class WeekendDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 4, 9, 0, tzinfo=tz)

    calls: list[tuple[date, bool]] = []
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    monkeypatch.setattr(module, "datetime", WeekendDateTime)
    monkeypatch.setattr(module, "_recent_missing_report_dates", lambda _date: [])
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: True)
    monkeypatch.setattr(
        module,
        "_run_once",
        lambda report_date, *, offline, timeout_seconds: (
            calls.append((report_date, offline)) or "full"
        ),
    )
    monkeypatch.setattr(module, "_write_status", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--attempts", "1"])

    assert module.main() == 0
    assert calls == [(date(2026, 10, 4), False)]


def test_running_job_crosses_midnight_and_handles_new_day_before_backfill(tmp_path, monkeypatch):
    module = _load_script(tmp_path)
    class Clock(datetime):
        current = datetime.fromisoformat("2026-11-07T23:59:30+08:00")
        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    calls = []
    def run_once(day, **kwargs):
        calls.append(day)
        Clock.current = datetime.fromisoformat("2026-11-08T00:01:30+08:00")
        return "full"

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(module, "_run_once", run_once)
    monkeypatch.setattr(module, "_backfill_recent_reports", lambda day, _: calls.append(("backfill", day)))
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py"])
    assert module.main() == 0
    assert calls == [date(2026, 11, 7), date(2026, 11, 8), ("backfill", date(2026, 11, 8))]


def test_missing_weekend_report_tries_online_news_before_offline_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script(tmp_path)

    class MondayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 5, 9, 0, tzinfo=tz)

    calls: list[tuple[date, bool]] = []
    outcomes = iter(("full", "failed", "degraded"))
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    monkeypatch.setattr(module, "datetime", MondayDateTime)
    monkeypatch.setattr(
        module,
        "_recent_missing_report_dates",
        lambda _date: [date(2026, 10, 4)],
    )
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: False)

    def fake_run_once(report_date, *, offline, timeout_seconds):
        calls.append((report_date, offline))
        return next(outcomes)

    monkeypatch.setattr(module, "_run_once", fake_run_once)
    monkeypatch.setattr(module, "_write_status", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--attempts", "1"])

    assert module.main() == 0
    assert calls == [
        (date(2026, 10, 5), False),
        (date(2026, 10, 4), False),
        (date(2026, 10, 4), True),
    ]


def test_degraded_existing_report_is_preserved_when_online_retry_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script(tmp_path)

    class MondayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 5, 9, 0, tzinfo=tz)

    calls: list[tuple[date, bool]] = []
    outcomes = iter(("full", "failed"))
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    monkeypatch.setattr(module, "datetime", MondayDateTime)
    monkeypatch.setattr(
        module,
        "_recent_missing_report_dates",
        lambda _date: [date(2026, 10, 4)],
    )
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: True)

    def fake_run_once(report_date, *, offline, timeout_seconds):
        calls.append((report_date, offline))
        return next(outcomes)

    monkeypatch.setattr(module, "_run_once", fake_run_once)
    monkeypatch.setattr(module, "_write_status", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--attempts", "1"])

    assert module.main() == 0
    assert calls == [
        (date(2026, 10, 5), False),
        (date(2026, 10, 4), False),
    ]


def test_multiple_missing_dates_limit_historical_network_refresh_to_one(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script(tmp_path)

    class MondayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 5, 9, 0, tzinfo=tz)

    calls: list[tuple[date, bool]] = []
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    monkeypatch.setattr(module, "datetime", MondayDateTime)
    monkeypatch.setattr(
        module,
        "_recent_missing_report_dates",
        lambda _date: [date(2026, 10, 2), date(2026, 10, 3), date(2026, 10, 4)],
    )
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: False)

    def fake_run_once(report_date, *, offline, timeout_seconds):
        calls.append((report_date, offline))
        return "degraded" if offline else "full"

    monkeypatch.setattr(module, "_run_once", fake_run_once)
    monkeypatch.setattr(module, "_write_status", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--attempts", "1"])

    assert module.main() == 0
    assert calls == [
        (date(2026, 10, 5), False),
        (date(2026, 10, 2), True),
        (date(2026, 10, 3), True),
        (date(2026, 10, 4), False),
    ]


def test_network_preflight_accepts_any_verified_https_provider(monkeypatch) -> None:
    module = _load_script()
    calls: list[str] = []
    closed = []

    class Response:
        status_code = 200
        def close(self): closed.append(True)

    def fake_get(url, **kwargs):
        calls.append(url)
        assert kwargs["timeout"] == (2, 2)
        assert kwargs["stream"] is True
        assert kwargs["allow_redirects"] is False
        assert kwargs.get("verify", True) is True
        if url != "https://api.kraken.com/0/public/Time":
            raise requests.ConnectionError("provider unavailable")
        return Response()

    monkeypatch.setattr(module.requests, "get", fake_get)

    assert module._network_ready() is True
    assert calls == list(module.CORE_DATA_PROBE_URLS)
    assert closed == [True]


@pytest.mark.parametrize("status", [200, 302, 403, 429, 500])
def test_local_dns_failure_cannot_suppress_reachable_https_transport(monkeypatch, status):
    module = _load_script()
    calls = []
    def dns_failure(*args, **kwargs):
        raise socket.gaierror("local resolver is unavailable")
    monkeypatch.setattr(socket, "getaddrinfo", dns_failure)
    class Response:
        status_code = status
        def close(self): calls.append("closed")
    monkeypatch.setattr(module.requests, "get", lambda *a, **kw: Response())
    # A configured transport/proxy can reach HTTPS independently of the local
    # resolver. Non-200 replies still permit other providers to run.
    assert module._network_ready() is True
    assert calls == ["closed"]


def test_network_preflight_is_bounded_and_preserves_tls_failure(monkeypatch):
    module = _load_script()
    failures = iter((requests.Timeout, requests.ConnectionError, requests.exceptions.SSLError, requests.Timeout))
    calls = []
    def fail(url, **kwargs):
        calls.append(url)
        assert kwargs["timeout"] == (2, 2)
        assert kwargs["stream"] is True
        assert kwargs["allow_redirects"] is False
        assert kwargs.get("verify", True) is True
        raise next(failures)("controlled transport outage")
    monkeypatch.setattr(module.requests, "get", fail)
    assert module._network_ready() is False
    assert calls == list(module.CORE_DATA_PROBE_URLS)


def test_network_preflight_skips_full_subprocess_when_all_https_probes_fail(monkeypatch) -> None:
    module = _load_script()
    monkeypatch.setattr(module, "_network_ready", lambda: False)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("full subprocess must not start when every HTTPS probe fails")
        ),
    )

    assert (
        module._run_once(
            date(2026, 10, 2),
            offline=False,
            timeout_seconds=60,
        )
        == "failed"
    )


def test_degraded_full_attempt_is_retried_and_not_recorded_as_full(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script(tmp_path)
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    outcomes = iter(("degraded", "failed"))
    attempts: list[bool] = []
    statuses: list[tuple[str, str]] = []

    def fake_run_once(_report_date, *, offline, timeout_seconds):
        attempts.append(offline)
        return next(outcomes)

    monkeypatch.setattr(module, "_run_once", fake_run_once)
    monkeypatch.setattr(module, "_artifacts_valid", lambda _report_date: True)
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(
        module,
        "_write_status",
        lambda _report_date, state, mode, _message: statuses.append((state, mode)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_daily_resilient.py",
            "--date",
            "2026-09-28",
            "--attempts",
            "2",
            "--retry-delay",
            "0",
        ],
    )

    assert module.main() == 0
    assert attempts == [False, False]
    assert statuses == [("success", "degraded")]


def test_unavailable_report_is_published_without_replaying_stale_prices(tmp_path: Path) -> None:
    module = _load_script(tmp_path)
    module.REPORTS_DIR = tmp_path
    report_date = date(2026, 10, 2)

    module._publish_unavailable_report(
        report_date,
        "完整資料與離線快取都未通過價格安全檢查",
    )

    paths = module._report_paths(report_date)
    assert module._artifacts_valid(report_date) is True
    html = paths.html.read_text(encoding="utf-8")
    assert "本日市場資料暫時無法安全驗證" in html
    assert "不顯示未經驗證的收盤價" in html
    assert "每日股票研究 - 2026-10-02" in html


def test_failed_price_safety_checks_publish_an_unavailable_report(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script(tmp_path)
    module.REPORTS_DIR = tmp_path / "reports"
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    statuses: list[tuple[str, str, str]] = []

    monkeypatch.setattr(module, "_recent_missing_report_dates", lambda _date: [])
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(module, "_run_once", lambda *_args, **_kwargs: "failed")
    monkeypatch.setattr(
        module,
        "_write_status",
        lambda _date, state, mode, message: statuses.append((state, mode, message)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_daily_resilient.py",
            "--date",
            "2026-10-02",
            "--attempts",
            "1",
        ],
    )

    assert module.main() == 0
    assert statuses == [
        ("success", "unavailable", "線上與快取重建皆未通過報表驗證")
    ]
    assert module._artifacts_valid(date(2026, 10, 2)) is True


def test_failed_refresh_cannot_overwrite_existing_verified_report(tmp_path, monkeypatch):
    module = _load_script(tmp_path)
    module.REPORTS_DIR = tmp_path / "reports"
    module.LOG_DIR = tmp_path
    module.LOCK_PATH = tmp_path / "daily-run.lock"
    module.STATUS_PATH = tmp_path / "daily-run-status.json"
    monkeypatch.setattr(module, "_read_status", lambda: {})
    monkeypatch.setattr(module, "_artifacts_valid", lambda _date: True)
    monkeypatch.setattr(module, "_run_once", lambda *a, **kw: "failed")
    monkeypatch.setattr(module, "_publish_unavailable_report", lambda *a: (_ for _ in ()).throw(AssertionError("must preserve the report")))
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--date", "2026-10-29"])
    assert module.main() == 0
    status = module.STATUS_PATH.read_text(encoding="utf-8")
    assert "degraded" in status
    assert "保留本日既有有效報表" in status


def _taiwan_snapshot(module, at, *, session="2026-11-05", close=102.75, rsi=54.25):
    config = load_config(module.CONFIG_PATH)
    ticker = config.tickers[0]
    value = ValuationSnapshot(ticker.symbol, date.fromisoformat(session), "已完成收盤測試來源", {
        "last_close": close, "previous_close": 100.0, "rsi_14": rsi, "market_cap": 1e9,
        "price_history_as_of_date": session, "price_basis": "completed_daily_close",
        "ttm_eps": 6.0, "next_fy_eps": 8.0, "period_schema_version": 1,
        "metric_periods": {"next_fy_eps": "NEXT_FY"},
    }, at)
    event = EarningsDate(ticker.symbol, ticker.company_name, date(2026, 11, 16),
                         "after_market", None, None, None, None, "公司已排程", at)
    item = TickerReport(ticker, [], [], value, event)
    return DailyReport(at.date(), at, [item], settings=config.settings)


@pytest.mark.parametrize("cache_available", [True, False])
def test_full_report_is_rechecked_at_next_close_and_recovers(tmp_path, monkeypatch, cache_available):
    module = _load_script(tmp_path)
    module.CONFIG_PATH = tmp_path / "watchlist.yaml"
    module.CONFIG_PATH.write_text("tickers:\n- symbol: 2330.TW\n  company_name: 台積電\n", encoding="utf-8")
    at = datetime.fromisoformat("2026-11-06T09:00:00+08:00")
    class Clock(datetime):
        current = at
        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["run_daily_resilient.py", "--date", "2026-11-06"])
    write_report(_taiwan_snapshot(module, at), module.REPORTS_DIR)
    module._write_status(at.date(), "success", "full", "晨報完成")
    initial_status = module._read_status()
    clock = {"provider_up": False}
    calls = []

    def run(command, **kwargs):
        offline = "--offline" in command
        calls.append(offline)
        if offline and not cache_available:
            return SimpleNamespace(returncode=1)
        report = _taiwan_snapshot(module, Clock.current, session="2026-11-05" if offline else "2026-11-06",
                                  close=102.75 if offline else 105.25)
        write_report(report, module.REPORTS_DIR)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "_network_ready", lambda: clock["provider_up"])
    Clock.current = at.replace(hour=9, minute=30)
    assert module.main() == 0
    assert not calls
    status = module._read_status()
    assert status["updated_at"] == initial_status["updated_at"]
    assert status["checked_at"] == Clock.current.isoformat()

    Clock.current = at.replace(hour=13, minute=30)
    assert module.main() == 0
    context = module.validate_report_paths(module._report_paths(at.date()), at.date())
    assert calls == [True]
    if cache_available:
        assert module._read_status()["mode"] == "degraded"
        assert context["report_audit"]["sessions"] == {"twse": "2026-11-06"}
        assert context["report_audit"]["price_gaps"] == ["2330.TW"]
    else:
        assert module._read_status()["mode"] == "unavailable"
        assert context["status"] == "unavailable"

    Clock.current = at.replace(hour=14)
    clock["provider_up"] = True
    assert module.main() == 0
    assert calls == [True, False]
    assert module._read_status()["mode"] == "full"
    latest = module.validate_report_paths(module._report_paths(at.date()), at.date())
    assert latest["report_audit"]["price_gaps"] == []
    assert "105.25" in module._report_paths(at.date()).html.read_text(encoding="utf-8")


@pytest.mark.parametrize("fault", ["close", "rsi", "eps", "earnings", "market", "expired-plan"])
def test_publication_rejects_damaged_dashboard_before_replacing_artifacts(tmp_path, monkeypatch, fault):
    from stock_daily_research import report as report_module

    module = _load_script(tmp_path)
    module.CONFIG_PATH = tmp_path / "watchlist.yaml"
    module.CONFIG_PATH.write_text("tickers:\n- symbol: 2330.TW\n  company_name: 台積電\n", encoding="utf-8")
    at = datetime.fromisoformat("2026-11-06T14:00:00+08:00")
    report = _taiwan_snapshot(module, at)
    paths = write_report(report, module.REPORTS_DIR)
    before = {path: path.read_bytes() for path in paths.html.parent.glob("2026-11-06*")}
    render = report_module.render_html_report

    def damaged(*args, **kwargs):
        html = render(*args, **kwargs)
        if fault in {"close", "rsi"}:
            field = "last_close" if fault == "close" else "rsi_14"
            bad, count = re.subn(rf'(<td data-report-field="{field}"[^>]*>)[^<]+', r"\g<1>999.00", html, count=1)
            assert count == 1
        elif fault == "eps":
            bad = html.replace("TTM 6.00／下一財年 8.00", "TTM 6.00／NTM 8.00")
        elif fault == "earnings":
            bad = html.replace("11/16 台北盤後", "11/06 台北盤後")
        elif fault == "market":
            bad = html.replace('data-company="台積電" data-market="twse"', 'data-company="台積電" data-market="us"', 1)
        else:
            bad = html.replace('<div class="ticker-head">', '<div class="execution-plan-grid">錯誤部位數量</div><div class="ticker-head">', 1)
        assert html != bad
        return bad

    monkeypatch.setattr(report_module, "render_html_report", damaged)
    with pytest.raises(RuntimeError, match="報表發布驗證失敗"):
        write_report(report, module.REPORTS_DIR)
    assert {path: path.read_bytes() for path in before} == before


def test_missing_rsi_and_watchlist_change_keep_same_session_report_in_refresh_queue(tmp_path, monkeypatch):
    module = _load_script(tmp_path)
    module.CONFIG_PATH = tmp_path / "watchlist.yaml"
    config = "tickers:\n- symbol: 2330.TW\n  company_name: 台積電\n"
    module.CONFIG_PATH.write_text(config, encoding="utf-8")
    at = datetime.fromisoformat("2026-11-06T09:00:00+08:00")
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", Clock)
    write_report(_taiwan_snapshot(module, at, rsi=None), module.REPORTS_DIR)
    assert module._refresh_is_degraded(at.date())
    write_report(_taiwan_snapshot(module, at), module.REPORTS_DIR)
    assert not module._refresh_is_degraded(at.date())
    module.CONFIG_PATH.write_text(config + "- symbol: 0050.TW\n  company_name: 元大台灣50\n", encoding="utf-8")
    assert module._refresh_is_degraded(at.date())


@pytest.mark.parametrize(("now", "last", "complete"), [
    ("2026-12-11T05:29", "2026-12-11T01:00", True),
    ("2026-12-11T05:30", "2026-12-11T01:00", False),
    ("2026-12-11T06:00", "2026-12-11T05:35", True),
    ("2026-12-11T07:00", "2026-12-11T05:35", False),
    ("2026-12-11T07:10", "2026-12-11T07:05", True),
    ("2026-12-11T08:00", "2026-12-11T07:05", False),
    ("2026-12-26T07:00", "2026-12-26T01:00", True),
])
def test_post_us_close_retry_and_holiday(tmp_path, monkeypatch, now, last, complete):
    module = _load_script(tmp_path)
    instant = datetime.fromisoformat(now).replace(tzinfo=module.TIMEZONE)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)
    monkeypatch.setattr(module, "datetime", Clock)
    assert module._completed_for_morning_window({"updated_at":last + ":00+08:00"}, instant.date()) is complete
