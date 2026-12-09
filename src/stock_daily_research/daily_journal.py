"""Daily reading companion, derived from the same evidence as the dashboard.

The deterministic digest always works offline. A scheduled Codex review can
enrich it, but only while its input fingerprint still matches this report.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, replace
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .models import DailyReport


MARKETS = (("us", "美股"), ("taiwan", "台股"), ("crypto", "加密資產"))
SCHEMA_VERSION = 1
MAX_DAILY_REVIEW_CHARS = 300


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _changes(report: DailyReport) -> list[dict[str, str]]:
    """Compare dated persisted observations, excluding this day's reruns."""
    from .report import SCORE_TREND_MEANINGFUL_DELTA

    ranked: list[tuple[float, dict[str, str]]] = []
    for item in report.ticker_reports:
        symbol = item.ticker.symbol
        points = sorted(
            (p for p in report.ticker_history.get(symbol, [])
             if p.report_date <= report.report_date and p.generated_at <= report.generated_at),
            key=lambda p: (p.report_date, p.generated_at), reverse=True,
        )
        current = next((p for p in points if p.report_date == report.report_date), None)
        previous = next((p for p in points if p.report_date < report.report_date), None)
        if current is None or previous is None:
            continue
        evidence: list[str] = []
        priority = 0.0
        if (current.thesis_state and previous.thesis_state
                and current.thesis_state != previous.thesis_state):
            labels = {"building": "建立中", "active": "有效", "weakening": "轉弱", "broken": "失效"}
            evidence.append(f"投資論點：{labels.get(previous.thesis_state, previous.thesis_state)} → "
                            f"{labels.get(current.thesis_state, current.thesis_state)}")
            priority = 100.0
        # Reused weekend/cache prices and changed score rules are not new signals.
        if (current.score_data_date and previous.score_data_date
                and previous.score_data_date < current.score_data_date <= report.report_date):
            for field, rule, label in (
                ("health_score", "health_rule_version", "健康分數"),
                ("right_side_score", "right_side_rule_version", "右側分數"),
            ):
                before, after = _number(getattr(previous, field)), _number(getattr(current, field))
                if (before is not None and after is not None
                        and getattr(current, rule) and getattr(current, rule) == getattr(previous, rule)
                        and abs(after - before) >= SCORE_TREND_MEANINGFUL_DELTA):
                    evidence.append(f"{label} {before:.0f} → {after:.0f}（{after-before:+.0f}）")
                    priority = max(priority, abs(after-before))
        if evidence:
            ranked.append((priority, {
                "headline": f"{symbol} 較 {previous.report_date.isoformat()}",
                "detail": "；".join(evidence),
                "action": "回到個股卡片核對變化與原有計畫，再決定是否調整。",
                "anchor": f"#ticker-{symbol.lower()}",
            }))
    ranked.sort(key=lambda row: row[0], reverse=True)
    return [row for _, row in ranked[:4]]


def build_daily_journal(report: DailyReport) -> dict[str, object]:
    # Local import keeps the report writer and this derived view independent.
    from .report import (
        _daily_summary_reasons, _market_bucket, data_quality_overview,
        format_twn_datetime, morning_actions, important_news,
        taiwan_market_pulse_view, todays_focus, earnings_delta, earnings_display,
    )
    report_zone = ZoneInfo(getattr(report.settings, "report_timezone", "Asia/Taipei"))

    markets: list[dict[str, object]] = []
    for key, label in MARKETS:
        items = [item for item in report.ticker_reports if _market_bucket(item.ticker.market) == key]
        symbols = {item.ticker.symbol for item in items}
        scoped = replace(
            report, ticker_reports=items,
            ticker_history={s: p for s, p in report.ticker_history.items() if s in symbols},
            research_states={s: p for s, p in report.research_states.items() if s in symbols},
            trade_journal=[t for t in report.trade_journal if t.ticker in symbols],
        )
        actions = morning_actions(scoped)
        priorities = [{
            "headline": str(a["display_headline"]),
            "detail": str(a["display_detail"]),
            "action": "核對個股計畫、資料日期與執行條件。",
            "anchor": str(a["anchor"]),
        } for a in actions[:3]]
        by_symbol = {item.ticker.symbol: item for item in items}
        for row, action in zip(priorities, actions):
            item = by_symbol.get(str(action["ticker"]))
            if item and item.earnings and action["label"] == "Earnings":
                row["detail"] += f" 來源：{item.earnings.source}；預估日需向公司確認。"
        focus = todays_focus(scoped) if items else {}
        candidates: list[dict[str, str]] = []
        for bucket, title, action in (
            ("no_action_before_event", "事件前暫停", "等財報或事件結果，再檢查原先假設。"),
            ("avoid_chase", "避免追高", "等待價格回到計畫區間，再確認風險。"),
            ("pullback_setup", "回檔觀察", "核對支撐、量能與失效條件；候選尚不等於進場。"),
            ("review_first", "優先研究", "先讀新聞與個股證據，再補齊觀察計畫。"),
        ):
            for row in focus.get(bucket, [])[:1]:
                symbol = row["item"].ticker.symbol
                candidates.append({
                    "headline": f"{symbol}｜{title}",
                    "detail": _daily_summary_reasons(row.get("reasons", [])),
                    "action": action, "anchor": f"#ticker-{symbol.lower()}",
                })
        holdings = [item for item in items if item.ticker.position.status == "holding"]
        risks: list[dict[str, str]] = []
        concentrations: set[str] = set()
        for item in holdings:
            pos, symbol = item.ticker.position, item.ticker.symbol
            parts: list[str] = []
            if not pos.stop_loss:
                parts.append("尚未設定停損價，無法完整估算停損風險")
            weight = _number(pos.portfolio_weight)
            cap = getattr(getattr(report.settings, "portfolio", None), "max_single_weight", None) or 15.0
            if weight is not None and weight > cap:
                concentrations.add(symbol)
                parts.append(f"部位比重 {weight:.1f}%，高於單一部位參考上限 {cap:g}%")
            if parts:
                risks.append({"headline": symbol, "detail": "；".join(parts),
                              "action": "先確認部位比重與可承受損失，再考慮增加曝險。",
                              "anchor": f"#ticker-{symbol.lower()}"})
        risks.sort(key=lambda row: row["headline"] not in concentrations)
        priced = [item for item in items if item.valuation and
                  (_number(item.valuation.metrics.get("last_close")) or 0) > 0]
        dates = sorted({str(item.valuation.metrics.get("price_history_as_of_date") or item.valuation.as_of_date)
                        for item in priced})
        quality = data_quality_overview(scoped)
        if not items:
            takeaway = "此市場尚未設定觀察標的。"
        elif not priced:
            takeaway = "缺少可用價格，先補齊資料；目前無法判斷市場狀態。"
        elif len(priced) < len(items):
            takeaway = f"有 {len(items)-len(priced)} 檔缺少價格；先處理資料缺漏，再確認決策。"
        elif actions:
            takeaway = f"有 {len(actions)} 項待確認事項，先看「{priorities[0]['headline']}」。"
        elif quality["flagged"]:
            takeaway = "目前未列出優先事項，但資料品質仍待確認，先檢查缺漏再判讀。"
        else:
            takeaway = "目前可用資料未觸發優先事項，按既有計畫觀察。"
        pulse = taiwan_market_pulse_view(scoped) if key == "taiwan" else {}
        news: list[dict[str, str]] = []
        for item, article, tier in important_news(scoped, limit=2):
            if (article.published_at is None or article.published_at > report.generated_at
                    or article.published_at.astimezone(report_zone).date() > report.report_date):
                continue
            url = article.url if article.url.startswith(("https://", "http://")) else ""
            news.append({"headline": f"{item.ticker.symbol}｜{article.title}",
                         "source": article.source, "date": article.published_at.isoformat(), "url": url})
        events = [{"headline": f"{item.ticker.symbol}｜{earnings_display(item, report.report_date, report.generated_at)['label']} 財報",
                   "detail": f"{earnings_display(item, report.report_date, report.generated_at)['detail']}；來源：{item.earnings.source}。",
                   "anchor": f"#ticker-{item.ticker.symbol.lower()}"}
                  for item in sorted(items, key=lambda i: i.earnings.earnings_date
                                     if i.earnings and i.earnings.earnings_date else date.max)
                  if item.ticker.has_earnings and item.earnings and item.earnings.earnings_date
                  and 0 <= earnings_delta(item, report.report_date) <= 7][:3]
        markets.append({
            "key": key, "label": label, "count": len(items), "priced": len(priced),
            "holdings": len(holdings), "data_dates": dates, "takeaway": takeaway,
            "sources": sorted({item.valuation.source for item in priced}),
            "priorities": priorities, "risks": risks[:3], "candidates": candidates[:3],
            "changes": _changes(scoped), "events": events, "news": news,
            "quality": quality,
            "pulse": {"regime_label": str(pulse.get("state_label") or ""),
                      "regime_detail": str(pulse.get("state_action") or ""),
                      "as_of_label": str(pulse.get("data_date_label") or "")},
        })
    macro = [{"name": event.name, "time": event.event_datetime.astimezone(report_zone).isoformat(),
              "source": event.source, "url": event.source_url if event.source_url.startswith(("https://", "http://")) else ""}
             for event in report.economic_events
             if 0 <= (event.event_datetime.astimezone(report_zone).date()-report.report_date).days <= 2][:3]
    return {
        "schema_version": SCHEMA_VERSION, "report_date": report.report_date.isoformat(),
        "generated_at": report.generated_at.isoformat(),
        "generated_label": format_twn_datetime(report.generated_at).replace("Taiwan Time", "台灣時間"),
        "report_file": f"{report.report_date.isoformat()}.html", "markets": markets,
        "macro": macro, "warnings": list(report.warnings),
        "review": "", "reviewed_at": "", "status": "available",
        "previous_review": "", "previous_reviewed_at": "",
    }


def _fingerprint(context: dict[str, object]) -> str:
    base = {key: value for key, value in context.items() if key not in {
        "fingerprint", "review", "reviewed_at", "previous_review", "previous_reviewed_at",
        "publication_schema",
    }}
    return hashlib.sha256(json.dumps(base, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _evidence_fingerprint(report: DailyReport) -> str:
    """Ignore retrieval/run timestamps, retaining all analytical inputs."""
    def evidence(value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if key in {"generated_at", "retrieved_at", "source_retrieved_at", "run_id", "is_new_event"}:
                    continue
                if key == "sma10_monitor":
                    if not item:
                        continue
                    if isinstance(item, dict) and item.get("status") in {"SUCCESS", "REUSED"}:
                        item = {**item, "status": "AVAILABLE"}
                result[key] = evidence(item)
            return result
        if isinstance(value, (list, tuple)):
            return [evidence(v) for v in value]
        return value
    payload = evidence(asdict(report))
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def prepare_daily_journal(report: DailyReport, source_markdown: str, review_path: Path,
                          *, source_html: str, source_brief: str,
                          available: bool = True, report_audit: dict | None = None,
                          sma10_artifacts: dict[Path, str] | None = None) -> dict[str, object]:
    context = build_daily_journal(report)
    context["evidence_fingerprint"] = _evidence_fingerprint(report)
    context["status"] = "available" if available else "unavailable"
    context["source_markdown_sha256"] = hashlib.sha256(source_markdown.encode()).hexdigest()
    context["source_html_sha256"] = hashlib.sha256(source_html.encode()).hexdigest()
    context["source_brief_sha256"] = hashlib.sha256(source_brief.encode()).hexdigest()
    if sma10_artifacts:
        context["sma10_sha256"] = {
            path.suffix: hashlib.sha256(content.encode()).hexdigest()
            for path, content in sma10_artifacts.items()
        }
    if report_audit is not None:
        context["report_audit"] = report_audit
    context["fingerprint"] = _fingerprint(context)
    try:
        review = json.loads(review_path.read_text(encoding="utf-8"))
        if (isinstance(review, dict) and (review.get("fingerprint") == context["fingerprint"]
                or review.get("evidence_fingerprint") == context["evidence_fingerprint"])
                and isinstance(review.get("review"), str)):
            context.update(review=review["review"], reviewed_at=str(review.get("reviewed_at", "")))
        elif isinstance(review, dict) and isinstance(review.get("review"), str):
            context.update(previous_review=review["review"],
                           previous_reviewed_at=str(review.get("reviewed_at", "")))
    except (OSError, ValueError):
        pass
    return context


def compact_daily_brief(context: dict[str, object]) -> dict[str, object]:
    """One conclusion, at most three existing facts, and one next step."""
    markets = context.get("markets", [])
    dates = [f"{m['label']} {'、'.join(m['data_dates'])}" for m in markets if m.get("data_dates")]
    review = str(context.get("review") or "").strip()
    short_review = review if len(review) <= MAX_DAILY_REVIEW_CHARS else ""
    points: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(market: dict, headline: str, detail: str, anchor: str = "") -> None:
        key = (str(market["key"]), anchor or headline)
        if len(points) >= 3 or key in seen:
            return
        text = f"{headline}：{detail}" if detail else headline
        if len(text) > 70:
            part = next((p for p in detail.split("；") if "比重" in p), "")
            text = f"{headline}：{part}" if part else headline
        points.append({"text": text, "href": str(context["report_file"]) + anchor})
        seen.add(key)

    unavailable = context.get("status") == "unavailable" or not any(m.get("priced") for m in markets)
    if unavailable:
        conclusion = "缺少有效行情，今天先補齊資料。" if any(m.get("count") for m in markets) else "尚無可用資料或觀察標的。"
        next_action = "先確認資料來源，再閱讀完整 report。"
    else:
        for market in markets:
            for row in market.get("risks", [])[:1]:
                add(market, str(row["headline"]), str(row["detail"]), str(row["anchor"]))
        for market in markets:
            pulse = market.get("pulse", {})
            if pulse.get("regime_label"):
                add(market, f"{market['label']}：{pulse['regime_label']}", str(pulse.get("regime_detail") or ""))
                continue
            for row in market.get("changes", []) or market.get("priorities", []):
                before = len(points)
                add(market, str(row["headline"]), str(row["detail"]), str(row["anchor"]))
                if len(points) > before:
                    break
        conclusion = "今天先核對持倉風險與重要變化。" if points else "本版未列出優先事項，按原有計畫觀察。"
        next_action = "先核對上述標的的原計畫與失效條件，再決定是否調整。"
    return {
        "review": short_review if not unavailable else "", "conclusion": conclusion,
        "points": points, "next_action": next_action,
        "data_note": "行情：" + "；".join(dates) if dates else "行情資料尚未取得。",
        "pending": bool(context.get("previous_review")) or bool(review and not short_review),
    }


def _daily_archive_dir(directory: Path, report_date: date) -> Path | None:
    if (directory.name == f"{report_date.month:02d}"
            and directory.parent.name == f"{report_date.year:04d}"
            and directory.parent.parent.name == "reports"):
        return directory.parent.parent.parent / "daily" / directory.parent.name / directory.name
    return None


def render_daily_artifacts(context: dict[str, object], directory: Path) -> dict[Path, str]:
    context = dict(context, publication_schema=2)
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                      autoescape=select_autoescape(["html.j2"]), trim_blocks=True, lstrip_blocks=True)
    stem = str(context["report_date"])
    rendered = {
        directory / f"{stem}-daily.md": env.get_template("daily_journal.md.j2").render(daily=context, brief=compact_daily_brief(context)).strip()+"\n",
        directory / f"{stem}-daily.html": env.get_template("daily_journal.html.j2").render(daily=context, brief=compact_daily_brief(context)).strip()+"\n",
        directory / f"{stem}-daily.json": json.dumps(context, ensure_ascii=False, indent=2)+"\n",
    }
    report_date = date.fromisoformat(stem)
    archive = _daily_archive_dir(directory, report_date)
    if archive is not None:
        view = dict(context)
        view["report_file"] = Path(os.path.relpath(
            directory.resolve() / f"{stem}.html", archive.resolve(),
        )).as_posix()
        for suffix in ("md", "html"):
            rendered[archive / f"{stem}-daily.{suffix}"] = env.get_template(
                f"daily_journal.{suffix}.j2",
            ).render(daily=view, brief=compact_daily_brief(view)).strip()+"\n"
        canonical = Path(os.path.relpath(archive.resolve(), directory.resolve())).as_posix()
        rendered[directory / f"{stem}-daily.html"] = env.get_template("daily_redirect.html.j2").render(
            daily=context, canonical_url=f"{canonical}/{stem}-daily.html",
        ).strip()+"\n"
        rendered[directory / f"{stem}-daily.md"] = (
            f"# Daily 重點日記 - {stem}\n\n"
            f"[開啟最新版日記]({canonical}/{stem}-daily.md)\n\n"
            f"<!-- stock-daily-version: {context['fingerprint']} -->\n"
        )
    return rendered


def validate_daily_artifacts(directory: Path, report_date: date) -> dict[str, object]:
    stem = report_date.isoformat()
    try:
        context = json.loads((directory / f"{stem}-daily.json").read_text(encoding="utf-8"))
        markdown = (directory / f"{stem}-daily.md").read_text(encoding="utf-8")
        html = (directory / f"{stem}-daily.html").read_text(encoding="utf-8")
        if (context.get("report_date") != stem or context.get("schema_version") != SCHEMA_VERSION
                or context.get("fingerprint") != _fingerprint(context)
                or not _sources_match(directory, stem, context)
                or not markdown.startswith(f"# Daily 重點日記 - {stem}")
                or not html.startswith("<!doctype html>") or "</html>" not in html
                or f"Daily 重點日記 - {stem}" not in html):
            raise ValueError("日期、指紋或內容不完整")
        if context.get("publication_schema", 1) >= 2:
            paths = [directory]
            archive = _daily_archive_dir(directory, report_date)
            if archive is not None:
                paths.append(archive)
            for location in paths:
                html = (location / f"{stem}-daily.html").read_text(encoding="utf-8")
                md = (location / f"{stem}-daily.md").read_text(encoding="utf-8")
                if (f'name="stock-daily-version" content="{context["fingerprint"]}"' not in html
                        or f"<!-- stock-daily-version: {context['fingerprint']} -->" not in md):
                    raise ValueError("日記入口或主檔版本不一致")
        return context
    except (OSError, UnicodeError, ValueError, AttributeError, TypeError) as exc:
        raise RuntimeError(f"Daily 日記產物檢查失敗：{exc}") from exc


def _sources_match(directory: Path, stem: str, context: dict[str, object]) -> bool:
    main_report_matches = all(context.get(f"source_{label}_sha256") == hashlib.sha256(
        (directory / f"{stem}{suffix}").read_bytes()).hexdigest()
        for label, suffix in (("markdown", ".md"), ("html", ".html"), ("brief", "-brief.txt")))
    if not main_report_matches or "sma10_sha256" not in context:
        return main_report_matches
    return context["sma10_sha256"] == {
        suffix: hashlib.sha256((directory / f"{stem}-sma10{suffix}").read_bytes()).hexdigest()
        for suffix in (".json", ".csv")
    }


def publish_daily_review(directory: Path, report_date: date, review_text: str, expected_fingerprint: str) -> None:
    """Attach a human/agent review only to the exact evidence it read."""
    from .publication import report_publication_lock
    with report_publication_lock(directory, report_date):
        _publish_daily_review_locked(directory, report_date, review_text, expected_fingerprint)


def _publish_daily_review_locked(directory: Path, report_date: date, review_text: str, expected_fingerprint: str) -> None:
    stem = report_date.isoformat()
    context = json.loads((directory / f"{stem}-daily.json").read_text(encoding="utf-8"))
    if context.get("report_date") != stem or context.get("status") != "available":
        raise ValueError("本日日記尚無可驗證資料，不能附加市場解讀")
    if (not expected_fingerprint or context.get("fingerprint") != expected_fingerprint
            or context["fingerprint"] != _fingerprint(context)
            or not _sources_match(directory, stem, context)):
        raise ValueError("報表已更新，請重新閱讀最新報表後再提交解讀")
    if not review_text.strip():
        raise ValueError("解讀內容不可為空")
    if len(review_text.strip()) > MAX_DAILY_REVIEW_CHARS:
        raise ValueError(f"Daily 解讀最多 {MAX_DAILY_REVIEW_CHARS} 字元；請改寫成一句結論、最多三個重點與一個下一步")
    context.update(review=review_text.strip(), reviewed_at=datetime.now(ZoneInfo("Asia/Taipei")).isoformat())
    context.update(previous_review="", previous_reviewed_at="")
    rendered = render_daily_artifacts(context, directory)
    rendered[directory / f"{stem}-daily-review.json"] = json.dumps({
        key: context[key] for key in ("fingerprint", "evidence_fingerprint", "review", "reviewed_at") if key in context
    }, ensure_ascii=False, indent=2)+"\n"
    for target, content in rendered.items():
        _atomic_write(target, content)


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
