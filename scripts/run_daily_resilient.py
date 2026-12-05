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
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

from stock_daily_research.report import ReportPaths, report_output_dir, validate_report_paths
from stock_daily_research.report_audit import audit_refresh_reason, completed_sessions, valid_audit, watchlist_scope
from stock_daily_research.config import load_config
from stock_daily_research.exchange_calendars import refresh_exchange_calendars
from stock_daily_research.daily_journal import prepare_daily_journal, render_daily_artifacts
from stock_daily_research.models import DailyReport


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PYTHON_EXE = PROJECT_ROOT / ".venv" / "bin" / "python"
RUNNER = PROJECT_ROOT / "run_daily.py"
REPORTS_DIR = PROJECT_ROOT / "reports"
CONFIG_PATH = PROJECT_ROOT / "watchlist.yaml"
LOG_DIR = PROJECT_ROOT / "logs"
STATUS_PATH = LOG_DIR / "daily-run-status.json"
LOCK_PATH = LOG_DIR / "daily-run.lock"
TIMEZONE = ZoneInfo("Asia/Taipei")
BACKFILL_LOOKBACK_DAYS = 7
CORE_REFRESH_FAILURE_MARKERS = (
    "10MA 資料未完整驗證",
    "最新完整交易日行情尚未取得",
    "FINRA 美股槓桿統計暫時無法更新",
    "Yahoo Finance 連線或暫時限流",
    "Nasdaq 公開資料連線暫時不可用",
    "Google News RSS 暫時無法連線",
    "Google News RSS DNS 解析失敗",
    "台灣官方資料來源暫時無法取得",
    "RSI 覆蓋率僅",
    "公司市值覆蓋率僅",
    "EPS 覆蓋率僅",
    "分析師目標覆蓋率僅",
    "離線備援模式",
    "News fetching skipped by --no-news.",
    "本日市場資料暫時無法安全驗證",
)
HISTORICAL_NEWS_REFRESH_MARKERS = (
    "Google News RSS 暫時無法連線",
    "Google News RSS DNS 解析失敗",
    "離線備援模式",
    "News fetching skipped by --no-news.",
    "本日市場資料暫時無法安全驗證",
)
CORE_DATA_PROBE_URLS = (
    "https://query1.finance.yahoo.com/v8/finance/chart/SPY?range=1d&interval=1d",
    "https://api.nasdaq.com/api/quote/SPY/summary?assetclass=stocks",
    "https://www.twse.com.tw/",
    "https://api.kraken.com/0/public/Time",
)
NETWORK_PROBE_TIMEOUT = (2, 2)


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
        # Existing archives predate the Daily companion. Do not regenerate
        # valid historical reports solely because the new companion is absent.
        validate_report_paths(
            _report_paths(report_date), report_date,
            require_daily=report_date >= datetime.now(TIMEZONE).date(),
        )
    except RuntimeError:
        return False
    return True


def _most_recent_verified_report_date(report_date: date, *, lookback_days: int = 31) -> date | None:
    """Return the latest complete prior report for an outage notice.

    This is deliberately an informational reference only.  The emergency
    artifact below never copies yesterday's values into today's report, since
    that would make a stale close look current.
    """
    for offset in range(1, max(1, lookback_days) + 1):
        candidate = report_date - timedelta(days=offset)
        if _artifacts_valid(candidate):
            return candidate
    return None


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace one report artifact atomically, never leaving a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_unavailable_report(report_date: date, reason: str) -> None:
    from stock_daily_research.publication import report_publication_lock
    with report_publication_lock(_report_paths(report_date).html.parent, report_date):
        _publish_unavailable_report_locked(report_date, reason)


def _publish_unavailable_report_locked(report_date: date, reason: str) -> None:
    """Publish an explicit availability notice when no safe price report exists.

    A total upstream/DNS outage must not look like a scheduler omission.  This
    is intentionally not a cache replay: it contains no price, percentage,
    signal, valuation, or earnings figures.  The normal job keeps retrying and
    atomically replaces this notice only after a price-validated report passes.
    """
    paths = _report_paths(report_date)
    prior_date = _most_recent_verified_report_date(report_date)
    prior_message = (
        f"最近一份通過驗證的完整報表日期：{prior_date.isoformat()}。"
        if prior_date is not None
        else "尚未找到可供參考的先前完整報表。"
    )
    heading = f"每日股票研究 - {report_date.isoformat()}"
    notice = "本日市場資料暫時無法安全驗證"
    detail = (
        f"原因：{reason}。系統沒有把過期價格或空白資料偽裝成今天的行情；"
        "背景排程會持續重試，取得足夠有效價格後自動覆寫此通知。"
    )
    rendered = {
        paths.html: (
            "<!doctype html>\n"
            '<html lang="zh-Hant"><head><meta charset="utf-8">'
            f"<title>{heading}｜{notice}</title>"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<style>body{margin:0;background:#10151d;color:#e6edf5;font-family:"
            "-apple-system,BlinkMacSystemFont,'Noto Sans TC',sans-serif}main{max-width:760px;"
            "margin:12vh auto;padding:32px}h1{font-size:28px}.notice{border-left:4px solid #f59e0b;"
            "background:#2d2215;padding:18px;border-radius:6px;font-size:18px}p,li{line-height:1.7;"
            "color:#c5cfdb}.muted{color:#9aa8b8}</style></head><body><main>"
            f"<h1>{heading}</h1><div class=\"notice\"><strong>{notice}</strong>"
            f"<p>{detail}</p></div><h2>本次處理</h2><ul>"
            "<li>不顯示未經驗證的收盤價、漲跌、RSI、估值或交易訊號。</li>"
            "<li>已保留先前有效報表；不會以舊資料冒充今日資料。</li>"
            "<li>排程將在網路與來源恢復後自動重新產生本日完整報表。</li>"
            f"</ul><p class=\"muted\">{prior_message}</p></main></body></html>\n"
        ),
        paths.markdown: (
            f"# Daily Stock Research - {report_date.isoformat()}\n\n"
            f"## {notice}\n\n{detail}\n\n"
            "- 不顯示未經驗證的收盤價、漲跌、RSI、估值或交易訊號。\n"
            "- 保留先前有效報表，且不以舊資料冒充今日資料。\n"
            "- 排程將在來源恢復後自動覆寫為完整報表。\n\n"
            f"{prior_message}\n"
        ),
        paths.brief: (
            f"Portfolio Brief - {report_date.isoformat()}\n"
            f"{notice}：{reason}。未顯示未經驗證的價格或交易訊號；背景排程會自動重試。\n"
        ),
    }
    daily = prepare_daily_journal(
        DailyReport(report_date=report_date, generated_at=datetime.now(TIMEZONE),
                    ticker_reports=[], warnings=[notice, detail]),
        rendered[paths.markdown],
        paths.html.with_name(f"{report_date.isoformat()}-daily-review.json"),
        source_html=rendered[paths.html], source_brief=rendered[paths.brief],
        available=False,
    )
    rendered.update(render_daily_artifacts(daily, paths.html.parent))
    for path, content in rendered.items():
        _atomic_write_text(path, content)
    validate_report_paths(paths, report_date)


def _refresh_is_degraded(report_date: date) -> bool:
    """Detect a safe cache-backed publication that still needs a later retry."""
    now = datetime.now(TIMEZONE)
    if report_date == now.date():
        try:
            context, scope = _current_evidence(report_date)
            reason = audit_refresh_reason(context, scope, now)
        except (RuntimeError, OSError, ValueError) as exc:
            reason = f"今日報表驗證未通過（{exc}）"
            context = {}
        if reason:
            print(f"{now.isoformat(timespec='seconds')} {report_date} 待更新：{reason}", flush=True)
            return True
        warnings = "\n".join(context.get("warnings", []))
        return any(marker in warnings for marker in CORE_REFRESH_FAILURE_MARKERS)
    try:
        html = _report_paths(report_date).html.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return True
    return any(marker in html for marker in CORE_REFRESH_FAILURE_MARKERS)


def _current_evidence(report_date: date) -> tuple[dict, dict[str, list]]:
    context = validate_report_paths(_report_paths(report_date), report_date) or {}
    try:
        scope = watchlist_scope(load_config(CONFIG_PATH).tickers)
    except (yaml.YAMLError, AttributeError, TypeError) as exc:
        raise RuntimeError("觀察清單格式無法核對") from exc
    observed = datetime.fromisoformat(str(context.get("generated_at", "")))
    if (observed.tzinfo is None or observed.astimezone(TIMEZONE).date() != report_date
            or observed > datetime.now(TIMEZONE)):
        raise RuntimeError("產生時間與報表日期不一致")
    return context, scope


def _safe_to_keep(report_date: date) -> bool:
    """An old file cannot retain active plans after its market closes again."""
    now = datetime.now(TIMEZONE)
    if report_date < now.date():
        return _artifacts_valid(report_date)
    try:
        context, scope = _current_evidence(report_date)
    except (RuntimeError, OSError, ValueError):
        return False
    audit = context.get("report_audit")
    if context.get("status") != "available" or not valid_audit(audit) or audit["scope"] != scope:
        return False
    sessions = completed_sessions({entry[0] for entry in scope.values()}, now)
    return all(
        symbol in audit["price_gaps"]
        or (sessions[entry[0]] is not None and audit["sessions"].get(entry[0]) == sessions[entry[0]])
        for symbol, entry in scope.items()
    )


def _historical_news_needs_refresh(report_date: date) -> bool:
    """Return true when a prior report may have missed its dated news window."""
    try:
        html = _report_paths(report_date).html.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return True
    return any(marker in html for marker in HISTORICAL_NEWS_REFRESH_MARKERS)


def _recent_missing_report_dates(
    anchor_date: date,
    *,
    lookback_days: int = BACKFILL_LOOKBACK_DAYS,
) -> list[date]:
    """Return missing prior calendar-day reports, oldest first."""
    candidates = [
        anchor_date - timedelta(days=offset)
        for offset in range(max(1, lookback_days), 0, -1)
    ]
    return [
        candidate
        for candidate in candidates
        if not _artifacts_valid(candidate) or _historical_news_needs_refresh(candidate)
    ]


def _network_ready() -> bool:
    """Probe HTTPS through the configured transport, including proxy DNS.

    Local DNS failure does not prove that requests cannot reach a provider.
    Any verified HTTPS response establishes connectivity; 403/429/5xx remain
    provider-level failures and must not suppress the other live providers.
    """
    for url in CORE_DATA_PROBE_URLS:
        try:
            response = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; StockDailyResearch/1.0)"},
                timeout=NETWORK_PROBE_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
        except requests.RequestException:
            continue
        # Only headers are needed. Do not read an unbounded response body or
        # hold an unused connection open during the report generation.
        response.close()
        return True
    return False


def _read_status() -> dict[str, object]:
    try:
        value = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_status(
    report_date: date, state: str, mode: str, message: str, *, updated_at: str | None = None,
) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(TIMEZONE).isoformat()
    payload = {
        "report_date": report_date.isoformat(),
        "state": state,
        "mode": mode,
        "message": message,
        "updated_at": updated_at or now,
        "checked_at": now,
    }
    # Report publication and 10MA data availability are separate facts.
    # A successfully published outage notice must not claim valid prices.
    if mode == "unavailable":
        payload["sma10_data_status"] = "FAILED"
    else:
        monitor_path = report_output_dir(REPORTS_DIR, report_date) / f"{report_date.isoformat()}-sma10.json"
        try:
            monitor = json.loads(monitor_path.read_text(encoding="utf-8"))
            if monitor.get("report_date") == report_date.isoformat() and monitor.get("status") in {"SUCCESS", "REUSED", "DEGRADED", "FAILED"}:
                payload["sma10_data_status"] = monitor["status"]
        except (OSError, ValueError, AttributeError):
            pass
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


def _completed_for_morning_window(status: dict[str, object], report_date: date) -> bool:
    """An early login report cannot consume the later morning refresh."""
    now = datetime.now(TIMEZONE)
    if report_date < now.date():
        return True
    try:
        completed = datetime.fromisoformat(str(status.get("updated_at", "")))
        if completed.tzinfo is None:
            return False
        completed = completed.astimezone(TIMEZONE)
    except (ValueError, TypeError):
        return False
    morning = now.replace(hour=8, minute=0, second=0, microsecond=0)
    window = morning if now >= morning else now.replace(hour=0, minute=0, second=0, microsecond=0)
    return completed.date() == report_date and window <= completed <= now


def _run_once(report_date: date, *, offline: bool, timeout_seconds: int) -> str:
    if not offline and not _network_ready():
        print(
            "核心資料來源 HTTPS 連線暫時不可用；略過耗時線上抓取，直接進入有日期快取備援。",
            file=sys.stderr,
        )
        return "failed"
    command = [
        str(PYTHON_EXE),
        str(RUNNER),
        "--date",
        report_date.isoformat(),
        "--strict-integrity",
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


def _refresh_calendars(report_date: date, *, ahead: bool = False) -> None:
    now = datetime.now(TIMEZONE)
    if report_date != now.date():
        return
    try:
        markets = {ticker.market for ticker in load_config(CONFIG_PATH).tickers}
        for note in refresh_exchange_calendars(markets, now, ahead=ahead):
            print(f"{now.isoformat(timespec='seconds')} {note}", flush=True)
    except (OSError, ValueError, yaml.YAMLError, AttributeError, TypeError) as exc:
        print(f"無法更新交易日曆快取：{type(exc).__name__}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Resilient daily report scheduler entrypoint.")
    parser.add_argument("--date", help="Report date in YYYY-MM-DD; defaults to Taipei today.")
    parser.add_argument("--attempts", type=int, default=1, help="Full-data attempts before offline fallback; the 30-minute scheduler provides later retries.")
    parser.add_argument("--retry-delay", type=int, default=20, help="Seconds between full-data attempts.")
    parser.add_argument("--timeout", type=int, default=300, help="Per-attempt timeout in seconds.")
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

        for _ in range(2):
            _refresh_calendars(report_date)
            outcome = _refresh_report(
                report_date, attempts=attempts, retry_delay=retry_delay,
                timeout_seconds=timeout_seconds, force=args.force,
            )
            today = datetime.now(TIMEZONE).date()
            if args.date is not None or today <= report_date:
                break
            # A calendar trigger may arrive while the previous date is still
            # running. Close that gap before starting optional backfills.
            report_date = today
        if outcome == 0 and args.date is None:
            _refresh_calendars(report_date, ahead=True)
            _backfill_recent_reports(report_date, timeout_seconds)
        return outcome


def _backfill_recent_reports(report_date: date, timeout_seconds: int) -> None:
    """Repair older reports only after the current report has been handled."""
    pending_dates = _recent_missing_report_dates(report_date)
    missing_dates = [
        candidate for candidate in pending_dates if not _artifacts_valid(candidate)
    ]
    refresh_dates = [
        candidate for candidate in pending_dates if _artifacts_valid(candidate)
    ]

    # Create older missing files quickly from dated caches so today's
    # report is not blocked by several full network runs. At most one
    # prior date performs a live, date-bounded news refresh per launch.
    for missing_date in missing_dates[:-1]:
        print(
            f"偵測到缺少 {missing_date.isoformat()} 報表；先用有日期快取補產。",
            flush=True,
        )
        outcome = _run_once(
            missing_date,
            offline=True,
            timeout_seconds=timeout_seconds,
        )
        if outcome != "degraded":
            print(
                f"{missing_date.isoformat()} 仍無法安全補產；保留缺漏並繼續今日工作。",
                file=sys.stderr,
            )

    refresh_date = (
        missing_dates[-1]
        if missing_dates
        else refresh_dates[-1]
        if refresh_dates
        else None
    )
    if refresh_date is not None:
        print(f"偵測到 {refresh_date.isoformat()} 報表缺漏或新聞待更新。", flush=True)
        had_valid_artifacts = _artifacts_valid(refresh_date)
        outcome = _run_once(
            refresh_date,
            offline=False,
            timeout_seconds=timeout_seconds,
        )
        if outcome == "failed" and not had_valid_artifacts:
            outcome = _run_once(
                refresh_date,
                offline=True,
                timeout_seconds=timeout_seconds,
            )
        if outcome in {"full", "degraded"}:
            print(
                f"{refresh_date.isoformat()} 報表已補產；"
                "若新聞或核心來源仍未完整，後續排程會再次更新。"
            )
        elif had_valid_artifacts:
            print(
                f"{refresh_date.isoformat()} 線上更新暫時失敗；"
                "保留既有有效報表，等待後續排程重試。",
                file=sys.stderr,
            )
        else:
            print(
                f"{refresh_date.isoformat()} 仍無法安全補產；保留缺漏並繼續今日工作。",
                file=sys.stderr,
            )

def _refresh_report(
    report_date: date, *, attempts: int, retry_delay: int, timeout_seconds: int, force: bool,
) -> int:
    status = _read_status()
    already_complete = (
        status.get("report_date") == report_date.isoformat()
        and status.get("state") == "success"
        and status.get("mode") == "full"
        and _artifacts_valid(report_date)
        and not _refresh_is_degraded(report_date)
        and _completed_for_morning_window(status, report_date)
    )
    if already_complete and not force:
        message = "已核對報表產物、觀察清單與最新完整交易日"
        _write_status(report_date, "success", "full", message, updated_at=str(status["updated_at"]))
        print(f"{datetime.now(TIMEZONE).isoformat(timespec='seconds')} {report_date} {message}。")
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

    if degraded_attempt is not None and _safe_to_keep(report_date):
        _write_status(
            report_date,
            "success",
            "degraded",
            f"第 {degraded_attempt} 次已安全發布快取備援；後續排程仍會重試核心來源",
        )
        print(f"{report_date.isoformat()} 已安全發布快取備援；後續排程會再嘗試完整更新。")
        return 0

    if _run_once(report_date, offline=True, timeout_seconds=timeout_seconds) == "degraded" and _safe_to_keep(report_date):
        _write_status(report_date, "success", "degraded", "完整資料失敗，已用最近有效快取發布")
        print(f"{report_date.isoformat()} 已用最近有效快取發布；後續排程會再嘗試完整更新。")
        return 0

    reason = "線上與快取重建皆未通過報表驗證"
    if _safe_to_keep(report_date):
        _write_status(report_date, "success", "degraded", "更新失敗，保留本日既有有效報表；後續排程重試")
        print(f"{report_date.isoformat()} 已保留本日既有有效報表；後續排程重試。", file=sys.stderr)
        return 0
    try:
        _publish_unavailable_report(report_date, reason)
    except Exception as exc:
        _write_status(report_date, "failed", "none", reason)
        print(
            f"{report_date.isoformat()} 無法發布資料暫不可用通知：{exc}",
            file=sys.stderr,
        )
        return 1
    _write_status(report_date, "success", "unavailable", reason)
    print(
        f"{report_date.isoformat()} 已發布資料暫不可用通知；背景排程會繼續重試。",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
