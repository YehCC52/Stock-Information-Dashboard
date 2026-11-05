from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime
from pathlib import Path


def _load_script():
    path = Path(__file__).parents[1] / "scripts" / "run_daily_resilient.py"
    spec = importlib.util.spec_from_file_location("run_daily_resilient_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_core_provider_warning_marks_report_as_degraded(tmp_path: Path) -> None:
    module = _load_script()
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
    module = _load_script()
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
    module = _load_script()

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


def test_missing_weekend_report_tries_online_news_before_offline_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script()

    class MondayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 5, 9, 0, tzinfo=tz)

    calls: list[tuple[date, bool]] = []
    outcomes = iter(("failed", "degraded", "full"))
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
        (date(2026, 10, 4), False),
        (date(2026, 10, 4), True),
        (date(2026, 10, 5), False),
    ]


def test_degraded_existing_report_is_preserved_when_online_retry_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script()

    class MondayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 5, 9, 0, tzinfo=tz)

    calls: list[tuple[date, bool]] = []
    outcomes = iter(("failed", "full"))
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
        (date(2026, 10, 4), False),
        (date(2026, 10, 5), False),
    ]


def test_multiple_missing_dates_limit_historical_network_refresh_to_one(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_script()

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
        (date(2026, 10, 2), True),
        (date(2026, 10, 3), True),
        (date(2026, 10, 4), False),
        (date(2026, 10, 5), False),
    ]


def test_network_preflight_accepts_any_resolving_core_host(monkeypatch) -> None:
    module = _load_script()
    calls: list[str] = []

    def fake_getaddrinfo(host, *_args, **_kwargs):
        calls.append(host)
        if host != "www.twse.com.tw":
            raise OSError("DNS unavailable")
        return [(None, None, None, None, None)]

    monkeypatch.setattr(module.socket, "getaddrinfo", fake_getaddrinfo)

    assert module._network_ready() is True
    assert calls == list(module.CORE_DATA_HOSTS)


def test_network_preflight_skips_full_subprocess_when_dns_is_down(monkeypatch) -> None:
    module = _load_script()
    monkeypatch.setattr(module, "_network_ready", lambda: False)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("full subprocess must not start without DNS")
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
    module = _load_script()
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
    module = _load_script()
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
    module = _load_script()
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
        ("success", "unavailable", "完整資料與離線快取都未通過價格安全檢查")
    ]
    assert module._artifacts_valid(date(2026, 10, 2)) is True


def test_failed_refresh_cannot_overwrite_existing_verified_report(tmp_path, monkeypatch):
    module = _load_script()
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
