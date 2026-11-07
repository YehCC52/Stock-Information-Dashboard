"""Verified annual exchange calendars cached for subsequent scheduled runs."""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from functools import lru_cache
from html import unescape
from pathlib import Path

import requests

from .taifex import _TableTextParser


CALENDAR_DIR = Path(__file__).resolve().parents[2] / "data" / "exchange_calendars"
SOURCES = {
    "twse": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule",
    "tpex": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate",
    "us": "https://www.nyse.com/trade/hours-calendars",
}
_MONTHS = "January February March April May June July August September October November December".split()


def _taiwan_days(year: int, rows: list[tuple[str, list[date], str]]) -> set[date]:
    closed = set()
    last_trade = next_trade = None
    for label, days, note in rows:
        if "債券" in label:
            continue
        if not days or any(day.year != year for day in days):
            raise ValueError("台股日曆日期缺漏或年份不符")
        if "春節前" in label and "最後交易日" in label:
            last_trade = days[0]
        elif "春節後" in label and "開始交易日" in label:
            next_trade = days[0]
        elif "開始交易" in label or "最後交易" in label:
            continue
        elif label == "端午節" or any(word in label + note for word in ("無交易", "休市", "放假", "補假")):
            closed.update(days)
        else:
            raise ValueError("台股日曆含無法辨識的日期分類")
    if last_trade is None or next_trade is None or not 4 <= (next_trade-last_trade).days <= 20:
        raise ValueError("台股日曆缺少完整春節開休市邊界")
    closed.update(last_trade+timedelta(days=offset) for offset in range(1, (next_trade-last_trade).days))
    weekdays = {day for day in closed if day.weekday() < 5}
    if not 12 <= len(weekdays) <= 40 or not any(day.month >= 10 for day in weekdays):
        raise ValueError("台股年度日曆不完整")
    return weekdays


def parse_twse_year(payload: dict, year: int) -> set[date]:
    if (payload.get("stat") != "ok" or not str(payload.get("title", "")).startswith(f"{year-1911} 年")
            or payload.get("fields") != ["日期", "名稱", "說明"]):
        raise ValueError("證交所未回傳要求年度的官方日曆")
    return _taiwan_days(year, [(label, [date.fromisoformat(day)], note) for day, label, note in payload["data"]])


def parse_tpex_year(payload: dict, year: int) -> set[date]:
    if payload.get("stat") != "ok" or payload.get("endDate") != f"{year}0101":
        raise ValueError("櫃買中心未回傳要求年度的官方日曆")
    parser = _TableTextParser()
    parser.feed(payload["data"]["html"])
    if not parser.rows or not parser.rows[0][0].startswith(f"中華民國{year-1911}年有價證券櫃檯買賣市場"):
        raise ValueError("櫃買中心日曆的標題年份不符")
    rows = []
    previous_label = ""
    for row in parser.rows[2:]:
        if "債券" in row[0]:
            continue
        if len(row) == 3 and re.match(r"\d+\s*月", row[0]):
            # A multi-day holiday's label is carried by the row above.
            label = previous_label
            dates, _, note = row
        elif len(row) == 3:
            label, dates, _ = row
            note = ""
        else:
            label, dates, _, note = row
        previous_label = label
        days = [date(year, int(month), int(day)) for month, day in re.findall(r"(\d+)\s*月\s*(\d+)\s*日", dates)]
        rows.append((label, days, note))
    return _taiwan_days(year, rows)


def _us_date(text: str, year: int) -> date:
    match = re.match(r"([A-Za-z]+), ([A-Za-z]+) (\d+)", text)
    if match is None or match[2] not in _MONTHS:
        raise ValueError("NYSE 日曆日期格式無法核對")
    day = date(year, _MONTHS.index(match[2])+1, int(match[3]))
    weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    if weekdays[day.weekday()] != match[1]:
        raise ValueError("NYSE 日曆日期與星期不符")
    return day


def parse_nyse_year(html: str, year: int) -> tuple[set[date], set[date]]:
    parser = _TableTextParser()
    parser.feed(html)
    index = next((i for i, row in enumerate(parser.rows) if row[0] == "Holiday" and str(year) in row), None)
    if index is None:
        raise ValueError("NYSE 尚無要求年度的官方日曆")
    column = parser.rows[index].index(str(year))
    holidays = {}
    for row in parser.rows[index+1:index+11]:
        name, text = row[0].replace("’", "'"), row[column]
        if name == "New Year's Day" and text.startswith("—") and date(year, 1, 1).weekday() >= 5:
            holidays[name] = None
        else:
            holidays[name] = _us_date(text, year)
    if len(holidays) != 10 or not {"New Year's Day", "Good Friday", "Thanksgiving Day", "Christmas Day"} <= holidays.keys():
        raise ValueError("NYSE 年度休市表不完整")

    text = " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())
    closing_days = set()
    for note in re.findall(r"Each market will close early at 1:00 p\.m\.\s*\([^)]*\)\s*on ([^.]+)", text):
        for raw, y in re.findall(r"([A-Za-z]+, [A-Za-z]+ \d+), (\d{4})", note):
            if int(y) == year:
                closing_days.add(_us_date(raw, year))
    closed = {day for day in holidays.values() if day is not None}
    if (holidays["Thanksgiving Day"] + timedelta(days=1) not in closing_days
            or closing_days & closed or any(day.weekday() >= 5 for day in closed | closing_days)):
        raise ValueError("NYSE 提前收盤或休市證據不完整")
    return closed, closing_days


@lru_cache(maxsize=48)
def _read_record(path: Path, modified_ns: int) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_path(market: str, year: int) -> Path:
    return CALENDAR_DIR / f"{market}-{year}.json"


def _record(market: str, year: int) -> dict:
    path = _record_path(market, year)
    try:
        return _read_record(path, path.stat().st_mtime_ns)
    except OSError:
        return {}


@lru_cache(maxsize=48)
def _parsed_dates(closed: tuple, early: tuple, year: int) -> tuple[frozenset[date], frozenset[date]] | None:
    try:
        holidays = frozenset(date.fromisoformat(value) for value in closed)
        short_days = frozenset(date.fromisoformat(value) for value in early)
    except (TypeError, ValueError):
        return None
    if len(holidays) < 9 or holidays & short_days or any(day.year != year for day in holidays | short_days):
        return None
    return holidays, short_days


def cached_exchange_year(market: str, year: int) -> tuple[frozenset[date], frozenset[date]] | None:
    record = _record(market, year)
    closed, early = record.get("closed"), record.get("early_close")
    if (record.get("source") != SOURCES.get(market) or record.get("year") != year
            or not isinstance(closed, list) or not isinstance(early, list)
            or any(not isinstance(value, str) for value in closed + early)):
        return None
    return _parsed_dates(tuple(closed), tuple(early), year)


def _fetch_exchange_year(market: str, year: int) -> tuple[set[date], set[date]]:
    params = {"response": "json", "queryYear": year-1911} if market == "twse" else (
        {"response": "json", "date": year} if market == "tpex" else None
    )
    response = requests.get(SOURCES[market], params=params, timeout=(3, 6))
    response.raise_for_status()
    if market == "us":
        return parse_nyse_year(response.text, year)
    payload = response.json()
    return (parse_twse_year(payload, year) if market == "twse" else parse_tpex_year(payload, year)), set()


def refresh_exchange_calendars(markets: set[str], now: datetime, *, ahead: bool = False) -> list[str]:
    """Check unknown years at most daily and retain the last verified year on failure."""
    from .market_sessions import market_calendar_known

    year = now.year + int(ahead)
    if ahead and now.month < 10:
        return []
    notes = []
    today = now.date().isoformat()
    for market in sorted(markets & SOURCES.keys()):
        prior = _record(market, year)
        record = dict(prior) if cached_exchange_year(market, year) else {}
        if prior.get("attempted_on") == today:
            continue
        if market_calendar_known(market, year):
            verified = record.get("verified_on")
            if not verified:
                continue  # The verified dates shipped with the app cover this year.
            try:
                if now.date() - date.fromisoformat(verified) < timedelta(days=7):
                    continue
            except (ValueError, TypeError):
                pass
        record.update(source=SOURCES[market], year=year, attempted_on=today)
        try:
            closed, early = _fetch_exchange_year(market, year)
            record.update(closed=sorted(day.isoformat() for day in closed),
                          early_close=sorted(day.isoformat() for day in early), verified_on=today)
            notes.append(f"{market.upper()} {year} 年官方交易日曆已核對")
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            notes.append(f"{market.upper()} {year} 年交易日曆待核對（{reason}）")
        CALENDAR_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CALENDAR_DIR, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                json.dump(record, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, _record_path(market, year))
            finally:
                temporary.unlink(missing_ok=True)
    return notes
