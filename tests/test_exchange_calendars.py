from datetime import date, datetime

import pytest

from stock_daily_research import exchange_calendars as calendars
from stock_daily_research.market_sessions import latest_completed_session_day, market_calendar_known, next_session_close


def test_wrong_year_is_never_cached_as_a_verified_calendar(tmp_path, monkeypatch):
    monkeypatch.setattr(calendars, "CALENDAR_DIR", tmp_path)
    attempts = []

    def official_data(market, year):
        attempts.append((market, year))
        # TWSE can answer a future-year query with a valid current-year table.
        calendars.parse_twse_year({"stat": "ok", "title": "115 年市場開休市日期",
                                   "fields": ["日期", "名稱", "說明"]}, year)
        pytest.fail("wrong-year response must be rejected")

    monkeypatch.setattr(calendars, "_fetch_exchange_year", official_data)
    now = datetime.fromisoformat("2026-11-07T08:00:00+08:00")
    assert calendars.refresh_exchange_calendars({"twse"}, now, ahead=True)
    assert not market_calendar_known("twse", 2027)
    assert not calendars.refresh_exchange_calendars({"twse"}, now.replace(hour=9), ahead=True)
    assert attempts == [("twse", 2027)]

    # The next scheduled check can activate the year after the official data
    # appears. This normalized sample is only used to exercise the cache path.
    closed = {date(2027, 1, 1), *(date(2027, 2, day) for day in range(1, 12)), date(2027, 12, 31)}
    monkeypatch.setattr(calendars, "_fetch_exchange_year", lambda *_: (closed, set()))
    assert calendars.refresh_exchange_calendars({"twse"}, now.replace(day=8), ahead=True)
    assert market_calendar_known("twse", 2027)
    january = datetime.fromisoformat("2027-01-01T14:00:00+08:00")
    assert latest_completed_session_day("twse", january) == date(2026, 12, 31)
    assert not market_calendar_known("tpex", 2027)


def test_tpex_stock_calendar_counts_rowspans_and_excludes_bond_market_dates():
    # These rows retain the official TPEx layout, including a carried label
    # and a holiday whose description is a merged cell.
    rows = [
        ["中華民國115年有價證券櫃檯買賣市場開（休）市日期表"],
        ["紀念節日名稱", "日期", "星期", "說明"],
        ["中華民國開國紀念日", "1月1日", "四", "放假"],
        ["國曆新年開始交易日", "1月2日", "五", "開始交易"],
        ["農曆春節前國際債券交易系統最後交易日", "2月10日", "二", "市場無交易"],
        ["農曆春節前股票交易系統最後交易日", "2月11日", "三", "市場無交易"],
        ["農曆除夕及春節", "2月15日 2月16日 2月17日 2月18日 2月19日 2月20日", "日 一 二 三 四 五", "放假"],
        ["農曆春節後開始交易日", "2月23日", "一", "開始交易"],
        ["和平紀念日", "2月27日", "五", "補假"],
        ["兒童節及民族掃墓節", "4月3日", "五", "補假"],
        ["4月6日", "一", "補假"],
        ["勞動節", "5月1日", "五", "放假"],
        ["端午節", "6月19日", "五"],
        ["國慶日", "10月9日", "五", "補假"],
        ["行憲紀念日", "12月25日", "五", "放假"],
    ]
    html = "<table>" + "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows) + "</table>"
    payload = {"stat": "ok", "endDate": "20260101", "data": {"html": html}}
    days = calendars.parse_tpex_year(payload, 2026)
    assert date(2026, 2, 11) not in days
    assert {date(2026, 2, 12), date(2026, 2, 20), date(2026, 4, 6), date(2026, 6, 19)} <= days
    with pytest.raises(ValueError, match="年度"):
        calendars.parse_tpex_year(payload, 2027)


@pytest.mark.parametrize("market,at,expected", [
    ("us", "2026-11-27T12:59:00-05:00", "2026-11-27T13:00:00-05:00"),
    ("twse", "2026-10-23T09:00:00+08:00", "2026-10-27T13:30:00+08:00"),
    ("crypto", "2026-11-07T07:59:00+08:00", "2026-11-07T00:00:00+00:00"),
])
def test_next_close_uses_exchange_timezone_and_holidays(market, at, expected):
    assert next_session_close(market, datetime.fromisoformat(at)) == datetime.fromisoformat(expected)
