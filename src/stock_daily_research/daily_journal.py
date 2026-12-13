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

from .market_sessions import completed_market_sessions_between, execution_price_integrity, is_market_session
from .models import DailyReport, TickerReport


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


def _new_holding_signals(holdings: list[TickerReport], prices: dict, monitor: dict) -> list[dict[str, str]]:
    symbols = {item.ticker.symbol for item in holdings}
    signals = []
    for row in monitor.get("rows", []):
        symbol = row["symbol"]
        if symbol not in symbols or row["quality"] != "VERIFIED":
            continue
        first_break = (row.get("consecutive_below_days") == 1 and row.get("streak_is_exact")
                       and row.get("signal") == "HOLD_WATCH")
        if first_break or row.get("event_on_target_date"):
            signals.append({"headline": f"{symbol}｜10MA 持倉風險",
                            "detail": f"{row['as_of_date']} · {row['reason']}",
                            "anchor": f"#ticker-{symbol.lower()}"})

    for item in holdings:
        symbol = item.ticker.symbol
        if not prices[symbol]["passed"]:
            continue
        metrics = item.valuation.metrics
        dates = metrics.get("chart_dates_60")
        closes = metrics.get("chart_close_60")
        if not isinstance(dates, list) or not isinstance(closes, list) or len(dates) != len(closes) or len(dates) < 2:
            continue
        previous, day = (date.fromisoformat(str(value)[:10]) for value in dates[-2:])
        market = item.ticker.market
        if not is_market_session(previous, market) or completed_market_sessions_between(previous, day, market=market):
            continue
        before, now = (_number(value) for value in closes[-2:])
        if not before or not now:
            continue
        broken = []
        for period in (20, 60):
            averages = metrics.get(f"chart_sma{period}_60")
            if not isinstance(averages, list) or len(averages) != len(dates):
                continue
            old_ma, new_ma = (_number(value) for value in averages[-2:])
            if old_ma and new_ma and before >= old_ma and now < new_ma:
                broken.append(f"{period}MA {item.ticker.currency} {new_ma:,.2f}")
        if broken:
            signals.append({"headline": f"{symbol}｜收盤新跌破均線",
                            "detail": f"{day} · 收盤 {now:,.2f} · {'、'.join(broken)}",
                            "anchor": f"#ticker-{symbol.lower()}"})
    return signals


def _dated_executions(report: DailyReport, market: str, prices: dict) -> list[dict[str, object]]:
    from .report import _market_bucket, _normalized_trade_fills

    executions = []
    for trade in report.trade_journal:
        if trade.status not in {"open", "closed"} or _market_bucket(trade.market) != market:
            continue
        completed_date = prices[trade.ticker]["expected_date"]
        for fill in _normalized_trade_fills(trade):
            if (not fill.fill_date or fill.fill_date not in {report.report_date, completed_date}
                    or not is_market_session(fill.fill_date, trade.market)):
                continue
            price, shares = _number(fill.price), _number(fill.shares)
            if not price or price <= 0 or not shares or shares <= 0:
                continue
            executions.append({"date": fill.fill_date.isoformat(), "symbol": trade.ticker,
                               "side": fill.side, "price": price, "shares": shares,
                               "currency": trade.currency})
    return sorted(executions, key=lambda row: (row["date"], row["symbol"]))


def build_daily_journal(report: DailyReport) -> dict[str, object]:
    # Local import keeps the report writer and this derived view independent.
    from .report import (
        _daily_summary_reasons, _market_bucket, data_quality_overview,
        format_twn_datetime, morning_actions, important_news,
        taiwan_market_pulse_view, todays_focus, earnings_delta, earnings_display,
        holding_risk_reviews, portfolio_risk_overview, sma10_monitor_view, strategy_screener,
    )
    report_zone = ZoneInfo(getattr(report.settings, "report_timezone", "Asia/Taipei"))
    monitor = sma10_monitor_view(report)
    holding_reviews = holding_risk_reviews(report, portfolio_risk_overview(report), monitor)
    breakout = next(group["rows"] for group in strategy_screener(report)["strategies"] if group["key"] == "breakout")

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
        actions = morning_actions(scoped, limit=None)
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
        ):
            for row in focus.get(bucket, [])[:1]:
                symbol = row["item"].ticker.symbol
                candidates.append({
                    "headline": f"{symbol}｜{title}",
                    "detail": _daily_summary_reasons(row.get("reasons", [])),
                    "action": action, "anchor": f"#ticker-{symbol.lower()}",
                })
        holdings = [item for item in items if item.ticker.position.status == "holding"]
        review = holding_reviews[key]
        risks = []
        for row in review["priority"]:
            details = [reason for flag, reason in zip(row["flags"], row["reasons"])
                       if flag in {"single_weight", "estimated_breach", "formal_alert", "repair"}]
            if details:
                risks.append({"headline": row["symbol"], "detail": "；".join(details), "anchor": row["anchor"]})
        groups = [{"headline": f"高相關集中 · {'、'.join(group['symbols'])}",
                   "detail": f"曝險 {group['weight']:.2f}%／上限 {group['limit']:g}%", "anchor": "#portfolio-overview"}
                  for group in sorted(review["groups"], key=lambda group: (-group["weight"], group["symbols"]))]
        priced = [item for item in items if item.valuation and
                  (_number(item.valuation.metrics.get("last_close")) or 0) > 0]
        prices = {item.ticker.symbol: execution_price_integrity(report, item) for item in items}
        verified_prices = sum(guard["passed"] for guard in prices.values())
        dates = sorted({guard["price_date"].isoformat() for guard in prices.values() if guard["price_date"]})
        quality = data_quality_overview(scoped)
        if not items:
            takeaway = "此市場尚未設定觀察標的。"
        elif not priced:
            takeaway = "缺少可用價格，先補齊資料；目前無法判斷市場狀態。"
        elif verified_prices < len(items):
            takeaway = f"有 {len(items)-verified_prices} 檔收盤待確認，先核對行情日期和來源。"
        elif actions:
            takeaway = f"有 {len(actions)} 項待確認事項，先看「{priorities[0]['headline']}」。"
        elif quality["flagged"]:
            takeaway = "目前未列出優先事項，但資料品質仍待確認，先檢查缺漏再判讀。"
        else:
            takeaway = "目前可用資料未觸發優先事項，按既有計畫觀察。"
        pulse = taiwan_market_pulse_view(scoped) if key == "taiwan" else {}
        news: list[dict[str, str]] = []
        for item, article, _tier in important_news(scoped, limit=2):
            if (article.published_at is None or article.published_at > report.generated_at
                    or article.published_at.astimezone(report_zone).date() > report.report_date):
                continue
            url = article.url if article.url.startswith(("https://", "http://")) else ""
            news.append({"headline": f"{item.ticker.symbol}｜{article.title}",
                         "source": article.source, "date": article.published_at.isoformat(), "url": url})
        events = []
        for item in holdings:
            days = earnings_delta(item, report.report_date) if item.ticker.has_earnings else None
            if days is None or not 0 <= days <= 7:
                continue
            event = earnings_display(item, report.report_date, report.generated_at)
            events.append({"headline": f"{item.ticker.symbol}｜財報倒數 {days} 天",
                           "detail": f"{event['label']} · {event['detail']} · {item.earnings.source}",
                           "days": days, "anchor": f"#ticker-{item.ticker.symbol.lower()}"})
        events.sort(key=lambda row: (row["days"], row["headline"]))
        signals = _new_holding_signals(holdings, prices, monitor if key == "us" else {})
        signals.extend({"headline": row["display_headline"], "detail": row["display_detail"], "anchor": row["anchor"]}
                       for row in actions if row["label"] in {"Entry zone", "Add zone", "Reduce zone", "Plan stop"})
        signals.extend({"headline": f"{row['ticker']}｜{row['breakout_status']}",
                        "detail": f"RSI {row['rsi']:.2f} · {row['reason']}" if row["rsi"] is not None else row["reason"],
                        "anchor": f"#{row['anchor']}"} for row in breakout if row["market"] == key)
        markets.append({
            "key": key, "label": label, "count": len(items), "priced": len(priced),
            "verified_prices": verified_prices,
            "holdings": len(holdings), "data_dates": dates, "takeaway": takeaway,
            "sources": sorted({item.valuation.source for item in priced}),
            "priorities": priorities, "risks": risks[:3], "candidates": candidates,
            "changes": _changes(scoped), "events": events, "news": news,
            "review_rows": groups + risks + events + signals,
            "executions": _dated_executions(scoped, key, prices),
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

    unavailable = context.get("status") == "unavailable" or not any(
        m.get("verified_prices", m.get("priced")) for m in markets
    )
    if unavailable:
        conclusion = "缺少有效行情，今天先補齊資料。" if any(m.get("count") for m in markets) else "尚無可用資料或觀察標的。"
        next_action = "先核對行情日期與資料來源，再閱讀完整報表。"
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
        "review": short_review if context.get("status") != "unavailable" else "", "conclusion": conclusion,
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
