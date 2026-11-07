"""FINRA's free monthly aggregate balances; never an account maintenance ratio."""
from __future__ import annotations

import calendar
import math
import re
import time
from datetime import date, datetime, timezone
from html.parser import HTMLParser

import requests

from .models import USMarginMonth, USMarginSnapshot

FINRA_MARGIN_URL = "https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"
FINRA_CACHE_HOURS = 24


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in {"th", "td"} and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in {"th", "td"} and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None


def _number(value: str) -> float | None:
    value = value.replace(",", "").replace("$", "").strip()
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def month_end(month: date) -> date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def parse_finra_margin(html: str, *, report_date: date, retrieved_at: datetime) -> USMarginSnapshot:
    parser = _Tables()
    parser.feed(html)
    found = {}
    for table in parser.tables:
        if not table:
            continue
        headers = [re.sub(r"[^a-z]", "", value.lower()) for value in table[0]]
        def column(fragment):
            return next((i for i, value in enumerate(headers) if fragment in value), None)
        month_col = column("monthyear")
        debit_col = column("debitbalances")
        cash_col = column("freecreditbalancesincustomerscash")
        margin_col = column("freecreditbalancesincustomerssecuritiesmargin")
        if month_col is None or debit_col is None:
            continue
        for row in table[1:]:
            try:
                # FINRA's public table uses Sep-26. Two-digit years are
                # interpreted only within the published 1997+ series.
                text = row[month_col].strip()
                month = next((i for i, name in enumerate(calendar.month_abbr) if i and text[:3].lower() == name.lower()), None)
                year_match = re.fullmatch(r"[A-Za-z]+[- /](\d{2}|\d{4})", text)
                if month is None or year_match is None:
                    continue
                year = int(year_match.group(1))
                if year < 100:
                    year += 1900 if year >= 97 else 2000
                period = date(year, month, 1)
                debit = _number(row[debit_col])
                if debit is None or month_end(period) > report_date:
                    continue
                def optional(index):
                    return _number(row[index]) if index is not None and index < len(row) else None
                observation = USMarginMonth(period, debit, optional(cash_col), optional(margin_col))
                if period in found and found[period] != observation:
                    raise ValueError("FINRA contains conflicting balances for one month")
                found[period] = observation
            except (IndexError, TypeError):
                continue
    if not found:
        raise ValueError("FINRA margin page has no usable monthly balances")
    return USMarginSnapshot(tuple(found[month] for month in sorted(found)), retrieved_at)


class FinraMarginProvider:
    def __init__(self, timeout_seconds: int = 10):
        self.timeout_seconds = timeout_seconds

    def fetch(self, report_date: date) -> USMarginSnapshot:
        for attempt in range(2):
            try:
                response = requests.get(FINRA_MARGIN_URL, timeout=self.timeout_seconds,
                                        headers={"User-Agent": "Mozilla/5.0 (personal stock research dashboard)"})
                response.raise_for_status()
                return parse_finra_margin(response.text, report_date=report_date, retrieved_at=datetime.now(timezone.utc))
            except requests.RequestException as error:
                status = getattr(getattr(error, "response", None), "status_code", None)
                if attempt or (status is not None and status != 429 and status < 500):
                    raise
                time.sleep(0.5)
        raise RuntimeError("FINRA request failed")
