"""Verified session dates used by execution gates, independent of quote scores.

Calendar sources: TWSE https://www.twse.com.tw/zh/trading/holiday.html
and NYSE https://www.nyse.com/trade/hours-calendars . Unknown calendar years
are unavailable for execution, rather than silently treated as ordinary days.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from .exchange_calendars import cached_exchange_year


TAIWAN_MARKET_HOLIDAYS = frozenset({
    date(2026, 1, 1),
    *(date(2026, 2, day) for day in range(12, 21)),
    date(2026, 2, 27), date(2026, 4, 3), date(2026, 4, 6),
    date(2026, 5, 1), date(2026, 6, 19), date(2026, 9, 25),
    date(2026, 9, 28), date(2026, 10, 9), date(2026, 10, 26), date(2026, 12, 25),
    # Exceptional typhoon closure, announced 2026-10-22; confirmed by the
    # exchange announcement and securities association's settlement notices:
    # https://www.taifex.com.tw/cht/11/announcement  https://www.twsa.org.tw/
    date(2026, 10, 23),
    # Typhoon Bavi closure: https://www.taifex.com.tw/enl/eng11/newsDetail.do?idx=10470&thetype=2
    date(2026, 7, 10),
})
US_MARKET_HOLIDAYS = frozenset({
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
    date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
    date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
    date(2028, 1, 17), date(2028, 2, 21), date(2028, 4, 14),
    date(2028, 5, 29), date(2028, 6, 19), date(2028, 7, 4),
    date(2028, 9, 4), date(2028, 11, 23), date(2028, 12, 25),
})
US_EARLY_CLOSES = frozenset({
    date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26),
    date(2028, 7, 3), date(2028, 11, 24),
})
_BUILTIN_YEARS = {"twse": {2026}, "tpex": {2026}, "us": {2026, 2027, 2028}}


def market_calendar_known(market: str, year: int) -> bool:
    return market == "crypto" or (market in _BUILTIN_YEARS and (
        year in _BUILTIN_YEARS[market] or cached_exchange_year(market, year) is not None
    ))


def is_market_session(day: date, market: str) -> bool:
    if market == "crypto":
        return True
    if market not in {"us", "twse", "tpex"}:
        return False
    if day.year in _BUILTIN_YEARS[market]:
        holidays = US_MARKET_HOLIDAYS if market == "us" else TAIWAN_MARKET_HOLIDAYS
    else:
        cached = cached_exchange_year(market, day.year)
        holidays = cached[0] if cached is not None else frozenset()
    return day.weekday() < 5 and day not in holidays


def completed_market_sessions_between(price_date: date, report_date: date, *, market: str) -> int:
    """Count sessions strictly after a price date and before an upper bound."""
    count = 0
    cursor = price_date + timedelta(days=1)
    while cursor < report_date:
        count += int(is_market_session(cursor, market))
        cursor += timedelta(days=1)
    return count


def last_completed_daily_date(market: str, instant: datetime) -> date:
    instant = instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant
    if market == "crypto":
        return instant.astimezone(timezone.utc).date() - timedelta(days=1)
    local = instant.astimezone(ZoneInfo("America/New_York" if market == "us" else "Asia/Taipei"))
    close = _close_time(market, local.date())
    return local.date() if (local.hour, local.minute) >= close else local.date() - timedelta(days=1)


def _close_time(market: str, day: date) -> tuple[int, int]:
    if market != "us":
        return 13, 30
    cached = cached_exchange_year(market, day.year) if day.year not in _BUILTIN_YEARS[market] else None
    early = cached[1] if cached is not None else US_EARLY_CLOSES
    return (13, 0) if day in early else (16, 0)


def next_session_close(market: str, instant: datetime) -> datetime | None:
    """First new complete daily bar after an existing report snapshot."""
    if market == "crypto":
        tomorrow = instant.astimezone(timezone.utc).date() + timedelta(days=1)
        return datetime.combine(tomorrow, time.min, timezone.utc)
    zone = ZoneInfo("America/New_York" if market == "us" else "Asia/Taipei")
    day = instant.astimezone(zone).date()
    for _ in range(32):
        if not market_calendar_known(market, day.year):
            return None
        if is_market_session(day, market):
            close = datetime.combine(day, time(*_close_time(market, day)), zone)
            if close > instant:
                return close
        day += timedelta(days=1)
    return None


def latest_completed_session_day(market: str, instant: datetime) -> date | None:
    candidate = last_completed_daily_date(market, instant)
    for _ in range(32):
        if not market_calendar_known(market, candidate.year):
            return None
        if is_market_session(candidate, market):
            return candidate
        candidate -= timedelta(days=1)
    return None


PRICE_BREAK_PCT = 40.0


def suspect_price_change(metrics):
    """A jump can be a split, a reused symbol, or a real move requiring review."""
    current, previous = metrics.get("last_close"), metrics.get("previous_close")
    if all(isinstance(v, (float, int)) and not isinstance(v, bool) and isfinite(v) and v > 0
           for v in (current, previous)):
        if abs(current - previous) * 100 >= previous * PRICE_BREAK_PCT:
            return (current - previous) / previous * 100
    if metrics.get("price_regime_change_date") and metrics["price_regime_change_date"] == str(metrics.get("price_history_as_of_date", ""))[:10]:
        return metrics.get("price_regime_change_pct")
    return None


def unverified_legacy_break(metrics):
    """Older cached indicators used a 50% reset; reject newly detected breaks."""
    version = metrics.get("technical_history_version")
    if isinstance(version, (int, float)) and version >= 5:
        return None
    closes, dates = metrics.get("chart_close_60"), metrics.get("chart_dates_60")
    if not isinstance(closes, list) or not isinstance(dates, list) or len(closes) != len(dates):
        return None
    for index in range(len(closes) - 1, 0, -1):
        change = suspect_price_change({"last_close": closes[index], "previous_close": closes[index-1]})
        if change is not None:
            return {"date": str(dates[index]), "change_pct": change}
    return None


def daily_bar_marked_incomplete(metrics) -> bool:
    # SQLite's metric column stores legacy scalar booleans as text.
    return metrics.get("price_history_complete") in (False, "False")


def execution_price_integrity(report, item) -> dict[str, object]:
    """A high technical score cannot make an unverified price actionable."""
    instant = report.generated_at
    instant = instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant
    settings = getattr(report, "settings", None)
    report_zone = ZoneInfo(getattr(settings, "report_timezone", "Asia/Taipei"))
    cutoff = datetime.combine(report.report_date + timedelta(days=1), time.min, report_zone) - timedelta(microseconds=1)
    instant = min(instant, cutoff)
    expected = latest_completed_session_day(item.ticker.market, instant)
    result = {"passed": False, "required": True, "key": "price_integrity", "label": "價格資料確認",
              "tone": "down", "price_date": None, "expected_date": expected, "as_of": instant}
    metrics = item.valuation.metrics if item.valuation else {}
    raw = metrics.get("price_history_as_of_date")
    try:
        price_date = date.fromisoformat(str(raw)[:10])
    except (ValueError, TypeError):
        result["detail"] = "價格日期未確認，暫停操作判斷"
        return result
    result["price_date"] = price_date
    close = metrics.get("last_close")
    if isinstance(close, bool) or not isinstance(close, (int, float)) or not isfinite(close) or close <= 0:
        result["detail"] = "缺少有效收盤價，暫停操作判斷"
        return result
    if suspect_price_change(metrics) is not None:
        result["detail"] = "單日變動達 40%，拆併股或證券身分待核對"
        return result
    if unverified_legacy_break(metrics):
        result["detail"] = "歷史價格斷點待重算，暫停操作判斷"
        return result
    version = metrics.get("technical_history_version")
    if (metrics.get("price_basis") not in (None, "completed_daily_close")
            or daily_bar_marked_incomplete(metrics)
            or not (metrics.get("price_basis") == "completed_daily_close"
                    or (isinstance(version, (int, float)) and not isinstance(version, bool) and version >= 4))):
        result["detail"] = "日線完成狀態未確認，暫停操作判斷"
        return result
    if expected is None:
        result["detail"] = "交易日曆尚未確認，暫停操作判斷"
        return result
    if not is_market_session(price_date, item.ticker.market) or price_date != expected:
        result["detail"] = f"價格日 {price_date.isoformat()}；應完成交易日 {expected.isoformat()}，暫停操作判斷"
        return result
    chart_dates = metrics.get("chart_dates_60")
    if isinstance(chart_dates, list) and chart_dates:
        try:
            parsed = [date.fromisoformat(str(value)[:10]) for value in chart_dates]
        except (ValueError, TypeError):
            result["detail"] = "技術日線日期未確認，暫停操作判斷"
            return result
        if parsed != sorted(set(parsed)) or parsed[-1] != price_date:
            result["detail"] = "價格與技術日線日期不一致，暫停操作判斷"
            return result
    result.update(passed=True, tone="up", detail=f"已確認完整日線 {price_date.isoformat()}")
    return result
