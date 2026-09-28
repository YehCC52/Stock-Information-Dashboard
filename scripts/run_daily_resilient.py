#!/usr/bin/env python3
"""Generate the daily report with retries, cache fallback, and artifact checks."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from stock_daily_research.report import ReportPaths, report_output_dir, validate_report_paths


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PYTHON_EXE = PROJECT_ROOT / ".venv" / "bin" / "python"
RUNNER = PROJECT_ROOT / "run_daily.py"
REPORTS_DIR = PROJECT_ROOT / "reports"
LOG_DIR = PROJECT_ROOT / "logs"
STATUS_PATH = LOG_DIR / "daily-run-status.json"
LOCK_PATH = LOG_DIR / "daily-run.lock"
TIMEZONE = ZoneInfo("Asia/Taipei")
CORE_REFRESH_FAILURE_MARKERS = (
    "Yahoo Finance 連線或暫時限流",
    "台灣官方資料來源暫時無法取得",
    "離線備援模式",
)


def _report_paths(report_date: date) -> ReportPaths:
    directory = report_output_dir(REPORTS_DIR, report_date)
    stem = report_date.isoformat()
    return ReportPaths(
        markdown=directory / f"{stem}.md",
        html=directory / f"{stem}.html",
        brief=directory / f"{stem}-brief.txt",
    )


def _artifacts_valid(report_date: date) -> bool:
    try:
        validate_report_paths(_report_paths(report_date), report_date)
    except RuntimeError:
        return False
    return True


def _refresh_is_degraded(report_date: date) -> bool:
    """Detect a safe cache-backed publication that still needs a later retry."""
    try:
        html = _report_paths(report_date).html.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return True
    return any(marker in html for marker in CORE_REFRESH_FAILURE_MARKERS)


def _read_status() -> dict[str, object]:
    try:
        value = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_status(report_date: date, state: str, mode: str, message: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "report_date": report_date.isoformat(),
        "state": state,
        "mode": mode,
        "message": message,
        "updated_at": datetime.now(TIMEZONE).isoformat(),
    }
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".daily-run-status.", suffix=".tmp", dir=LOG_DIR
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STATUS_PATH)
    finally:
        temporary.unlink(missing_ok=True)


def _run_once(report_date: date, *, offline: bool, timeout_seconds: int) -> str:
    command = [
        str(PYTHON_EXE),
        str(RUNNER),
        "--date",
        report_date.isoformat(),
    ]
    if offline:
        command.append("--offline")
    mode = "離線快取" if offline else "完整資料"
    print(f"開始產生 {report_date.isoformat()} 報表（{mode}）", flush=True)
    try:
        completed = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"{mode}產生超過 {timeout_seconds} 秒，已中止本次嘗試。", file=sys.stderr)
        return "failed"
    if completed.returncode != 0:
        print(f"{mode}產生失敗，退出碼 {completed.returncode}。", file=sys.stderr)
        return "failed"
    if not _artifacts_valid(report_date):
        print(f"{mode}命令完成，但產物檢查未通過。", file=sys.stderr)
        return "failed"
    if offline or _refresh_is_degraded(report_date):
        return "degraded"
    return "full"


def main() -> int:
    parser = argparse.ArgumentParser(description="Resilient daily report scheduler entrypoint.")
    parser.add_argument("--date", help="Report date in YYYY-MM-DD; defaults to Taipei today.")
    parser.add_argument("--attempts", type=int, default=2, help="Full-data attempts before offline fallback.")
    parser.add_argument("--retry-delay", type=int, default=20, help="Seconds between full-data attempts.")
    parser.add_argument("--timeout", type=int, default=1200, help="Per-attempt timeout in seconds.")
    parser.add_argument("--force", action="store_true", help="Regenerate even after a verified full-data success.")
    args = parser.parse_args()

    report_date = date.fromisoformat(args.date) if args.date else datetime.now(TIMEZONE).date()
    attempts = max(1, int(args.attempts))
    retry_delay = max(0, int(args.retry_delay))
    timeout_seconds = max(60, int(args.timeout))
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    with LOCK_PATH.open("a+", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("已有每日報表工作執行中，本次排程不重複啟動。", flush=True)
            return 0

        status = _read_status()
        already_complete = (
            status.get("report_date") == report_date.isoformat()
            and status.get("state") == "success"
            and status.get("mode") == "full"
            and _artifacts_valid(report_date)
        )
        if already_complete and not args.force:
            print(f"{report_date.isoformat()} 報表已通過產物檢查，本次不重複產生。")
            return 0

        degraded_attempt: int | None = None
        for attempt in range(1, attempts + 1):
            outcome = _run_once(
                report_date,
                offline=False,
                timeout_seconds=timeout_seconds,
            )
            if outcome == "full":
                _write_status(report_date, "success", "full", f"完整資料第 {attempt} 次產生成功")
                print(f"{report_date.isoformat()} 完整報表已發布並通過產物檢查。")
                return 0
            if outcome == "degraded":
                degraded_attempt = attempt
                print(
                    f"第 {attempt} 次已安全發布快取備援報表，但核心來源未完整更新。",
                    flush=True,
                )
            if attempt < attempts and retry_delay:
                print(f"{retry_delay} 秒後進行第 {attempt + 1} 次完整資料嘗試。", flush=True)
                time.sleep(retry_delay)

        if degraded_attempt is not None and _artifacts_valid(report_date):
            _write_status(
                report_date,
                "success",
                "degraded",
                f"第 {degraded_attempt} 次已安全發布快取備援；後續排程仍會重試核心來源",
            )
            print(f"{report_date.isoformat()} 已安全發布快取備援；後續排程會再嘗試完整更新。")
            return 0

        if _run_once(report_date, offline=True, timeout_seconds=timeout_seconds) == "degraded":
            _write_status(report_date, "success", "degraded", "完整資料失敗，已用最近有效快取發布")
            print(f"{report_date.isoformat()} 已用最近有效快取發布；後續排程會再嘗試完整更新。")
            return 0

        _write_status(report_date, "failed", "none", "完整資料與離線快取均未通過檢查")
        print(
            f"{report_date.isoformat()} 無法安全發布；已保留先前報表並記錄失敗狀態。",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
