from __future__ import annotations

import importlib.util
import sys
from datetime import date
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
