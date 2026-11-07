"""Checks shared by publication and the recurring report job."""
from __future__ import annotations

from datetime import datetime, timedelta
from html.parser import HTMLParser
from math import isfinite

from .market_sessions import execution_price_integrity, latest_completed_session_day
from .models import DailyReport, TickerConfig


AUDIT_VERSION = 1
REPORT_REFRESH_AGE = timedelta(hours=4)


def watchlist_scope(tickers: list[TickerConfig]) -> dict[str, list]:
    return {
        ticker.symbol: [ticker.market, ticker.currency, ticker.has_fundamentals, ticker.has_earnings]
        for ticker in tickers
    }


def completed_sessions(markets: set[str], at: datetime) -> dict[str, str | None]:
    return {
        market: day.isoformat() if (day := latest_completed_session_day(market, at)) else None
        for market in sorted(markets)
    }


def valid_rsi(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100


def audit_dashboard(report: DailyReport, html: str) -> dict[str, object]:
    """Compare the rendered decision fields to the validated report model."""
    from .report import (
        daily_change_pct, earnings_delta, earnings_display, eps_outlook,
        format_pct, fundamental_metric_provenance, metric_raw, price_provenance, valuation_pe_display,
    )
    from .valuation import format_metric_value

    view = _DashboardFields()
    view.feed(html)
    view.close()
    symbols = {item.ticker.symbol for item in report.ticker_reports}
    if set(view.rows) != symbols or set(view.cards) != symbols or view.duplicates:
        raise RuntimeError("報表發布驗證失敗：估值表或個股卡片的標的缺漏、重複或錯置")

    sessions = {}
    price_gaps = []
    rsi_gaps = []
    fundamentals_gaps = []
    for item in report.ticker_reports:
        ticker = item.ticker
        symbol = ticker.symbol
        metrics = item.valuation.metrics if item.valuation else {}
        row = view.rows[symbol]
        card = view.cards[symbol]
        guard = execution_price_integrity(report, item)
        day = guard["expected_date"]
        sessions[ticker.market] = day.isoformat() if day else None
        if not guard["passed"]:
            price_gaps.append(symbol)
        if not valid_rsi(metrics.get("rsi_14")):
            rsi_gaps.append(symbol)
        if ticker.has_fundamentals:
            cap = metrics.get("market_cap")
            if not _number(cap) or cap <= 0:
                fundamentals_gaps.append(f"{symbol} 市值")
            if ticker.market == "us" and not any(
                _number(metrics.get(key)) for key in ("ttm_eps", "forward_eps", "next_fy_eps")
            ):
                fundamentals_gaps.append(f"{symbol} EPS")

        eps = eps_outlook(item, report.report_date)
        pe = valuation_pe_display(item, report.report_date)
        event = earnings_display(item, report.report_date, report.generated_at)
        expected = {
            "last_close": format_metric_value(metrics.get("last_close")),
            "daily_change": format_pct(daily_change_pct(item)),
            "rsi_14": format_metric_value(metrics.get("rsi_14")),
            "market_cap": _join_text(
                format_metric_value(metrics.get("market_cap")),
                "資料舊" if fundamental_metric_provenance(item, "market_cap", report.report_date)["stale"] else "",
            ),
            "forward_pe": _join_text(format_metric_value(pe["value"]), pe["basis"], "資料舊" if pe["stale"] else ""),
            "eps": _join_text(eps["value_label"], eps["signal_label"], "資料舊" if eps.get("stale") else ""),
            "earnings": _join_text(event["label"], event["detail"]),
        }
        # Compare the displayed values as well as the data used for sorting.
        for key, value in expected.items():
            _require(row["fields"].get(key) == value, symbol, key)
        _require(card["fields"].get("price_provenance") == _join_text(price_provenance(item)), symbol, "價格來源與日期")
        _require(card["fields"].get("earnings") == _join_text(event["label"]), symbol, "個股財報日期")
        delta = earnings_delta(item, report.report_date)
        for entry in (row, card):
            attrs = entry["attrs"]
            _require(attrs.get("data-market") == ticker.market, symbol, "市場")
            _require(attrs.get("data-earnings-days") == _attr(delta), symbol, "財報排序")
            _require(attrs.get("data-rsi") == metric_raw(item, "rsi_14"), symbol, "RSI 排序")
        _require(row["attrs"].get("data-eps-growth") == _attr(eps["growth"]), symbol, "EPS 成長排序")
        _require(card["attrs"].get("data-eps-growth") == metric_raw(item, "eps_growth_pct"), symbol, "個股 EPS 成長")
        _require(row["attrs"].get("data-display-pe") == _attr(pe["value"]), symbol, "P/E 排序")
        _require(card["attrs"].get("data-last-close") == metric_raw(item, "last_close"), symbol, "個股收盤價")
        _require(guard["passed"] or not card["action_levels"], symbol, "未核實價格的操作提示")

    return {
        "version": AUDIT_VERSION,
        "scope": watchlist_scope([item.ticker for item in report.ticker_reports]),
        "sessions": sessions,
        "price_gaps": price_gaps,
        "rsi_gaps": rsi_gaps,
        "fundamentals_gaps": fundamentals_gaps,
    }


def valid_audit(audit: object) -> bool:
    return (
        isinstance(audit, dict)
        and type(audit.get("version")) is int
        and audit["version"] == AUDIT_VERSION
        and isinstance(audit.get("scope"), dict)
        and isinstance(audit.get("sessions"), dict)
        and isinstance(audit.get("price_gaps"), list)
        and isinstance(audit.get("rsi_gaps"), list)
        and isinstance(audit.get("fundamentals_gaps"), list)
    )


def audit_refresh_reason(context: dict[str, object], scope: dict[str, list], now: datetime) -> str:
    """Reassess the report when the job wakes up, even after a successful run."""
    audit = context.get("report_audit")
    if context.get("status") != "available" or not valid_audit(audit):
        return "尚無通過逐檔驗證的報表"
    if audit["scope"] != scope:
        return "觀察清單已變更"
    sessions = completed_sessions({entry[0] for entry in scope.values()}, now)
    if any(day is None for day in sessions.values()):
        return "交易日曆尚未確認"
    if audit["sessions"] != sessions:
        return "市場已有新完成日線"
    if audit["price_gaps"]:
        return f"{len(audit['price_gaps'])} 檔收盤尚未核實"
    if audit["rsi_gaps"]:
        return f"{len(audit['rsi_gaps'])} 檔 RSI 尚未取得"
    if audit["fundamentals_gaps"]:
        return f"{len(audit['fundamentals_gaps'])} 項市值或 EPS 尚未取得"
    observed = datetime.fromisoformat(str(context["generated_at"]))
    if now - observed >= REPORT_REFRESH_AGE:
        return "已到資料與新聞定期更新時間"
    return ""


def _join_text(*parts: object) -> str:
    return " ".join(" ".join(str(part) for part in parts if part).split())


def _attr(value: object) -> str:
    return "" if value is None else str(value)


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _require(condition: bool, symbol: str, field: str) -> None:
    if not condition:
        raise RuntimeError(f"報表發布驗證失敗：{symbol} 的 {field} 與已核實資料不一致")


class _DashboardFields(HTMLParser):
    """Read named cells and card fields, without running dashboard JavaScript."""

    def __init__(self) -> None:
        super().__init__()
        self.rows = {}
        self.cards = {}
        self.duplicates = False
        self._in_valuation = False
        self._row = None
        self._card = None
        self._field = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "tbody" and attrs.get("id") == "valuation-rows":
            self._in_valuation = True
        elif tag == "tr" and self._in_valuation:
            self._row = self._add_entry(self.rows, attrs)
        elif tag == "article" and "ticker-card" in classes:
            self._card = self._add_entry(self.cards, attrs)
        if self._card and (
            "execution-plan-grid" in classes or "execution-watch-reference" in classes
            or ("execution-status" in classes and "ready" in classes)
            or ("market-reading" in classes and "price-regime-reading" not in classes)
        ):
            self._card["action_levels"] = True
        if self._field is None and (entry := self._row or self._card) is not None:
            key = attrs.get("data-report-field")
            if key:
                self._field = (tag, key, entry, [])

    def _add_entry(self, entries, attrs):
        symbol = attrs.get("data-symbol")
        self.duplicates |= symbol in entries
        entry = {"attrs": attrs, "fields": {}, "action_levels": False}
        entries[symbol] = entry
        return entry

    def handle_data(self, data):
        if self._field is not None:
            self._field[3].append(data)

    def handle_endtag(self, tag):
        if self._field is not None and tag == self._field[0]:
            _, key, entry, text = self._field
            self.duplicates |= key in entry["fields"]
            entry["fields"][key] = _join_text(*text)
            self._field = None
        if tag == "tr":
            self._row = None
        elif tag == "tbody":
            self._in_valuation = False
        elif tag == "article":
            self._card = None
