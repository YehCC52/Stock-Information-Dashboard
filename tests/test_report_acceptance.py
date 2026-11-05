"""Exact outputs across multiple days; no provider or display shortcuts."""
from html.parser import HTMLParser
from pathlib import Path

import pytest

from earnings_acceptance_cases import replay_case, scenarios


class ValuationRows(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.rows = {}
        self.active = False
        self.row = None
        self.cell = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tbody" and attrs.get("id") == "valuation-rows":
            self.active = True
        if not self.active:
            return
        if tag == "tr":
            self.row = {"attrs": attrs, "cells": []}
        elif tag == "td" and self.row is not None:
            self.cell = []
        elif tag == "span" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, text):
        if self.active and self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag):
        if tag == "td" and self.row is not None and self.cell is not None:
            self.row["cells"].append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows[self.row["attrs"]["data-symbol"]] = self.row
            self.row = None
        elif tag == "tbody":
            self.active = False


def assert_exact_rows(html, manifest):
    rows = ValuationRows(html).rows
    assert set(rows) == set(manifest["rows"]), "missing ticker or wrong ticker identity"
    for symbol, expected in manifest["rows"].items():
        row = rows[symbol]
        assert row["attrs"]["data-market"] == expected["market"], (symbol, "market")
        assert row["attrs"]["data-earnings-days"] == (str(expected["delta"]) if expected["delta"] is not None else ""), (symbol, "reminder")
        assert row["cells"][1] == expected["price"], (symbol, "price")
        assert row["cells"][-1] == " ".join(filter(None, (expected["label"], expected["detail"]))), (symbol, "earnings")


@pytest.mark.parametrize("fixture,case", list(scenarios()), ids=lambda v: v.get("id", "evidence"))
@pytest.mark.parametrize("reverse_insert", [False, True], ids=["normal-insert", "reversed-insert"])
def test_exact_calendar_and_price_outputs_through_the_entire_pipeline(tmp_path, fixture, case, reverse_insert):
    report, manifest = replay_case(tmp_path, fixture, case, reverse_insert=reverse_insert)
    html_path = Path(manifest["html"])
    assert_exact_rows(html_path.read_text(encoding="utf-8"), manifest)
    by_symbol = {item.ticker.symbol: item for item in report.ticker_reports}
    for symbol, expected in manifest["rows"].items():
        item = by_symbol[symbol]
        actual_date = item.earnings.earnings_date.isoformat() if item.earnings else None
        assert actual_date == expected["source_date"], (case["id"], symbol, "calendar date")
    # Validate actual artifacts, including the Daily companion, not just a
    # render helper's returned string.
    markdown = html_path.with_suffix(".md").read_text(encoding="utf-8")
    assert f"# Daily Stock Research - {report.report_date}" in markdown
    daily_json = html_path.with_name(f"{report.report_date}-daily.json")
    assert daily_json.is_file()
    for symbol, expected in manifest["rows"].items():
        section = markdown.split(f"## {symbol} - ", 1)[1].split("\n## ", 1)[0]
        assert f"- Date: {expected['source_date'] or 'N/A'}" in section, (symbol, "Markdown date")


@pytest.mark.parametrize("before,after", [
    ("11/02 美東盤後", "11/09 美東盤後"),
    ("104.00", "N/A"),
    ('data-symbol="AAPL"', 'data-symbol="WRONG"'),
    ('data-earnings-days="5"', 'data-earnings-days="0"'),
    ("10/28 行程已過", "10/28 已公布"),
    ('data-company="aapl" data-market="us"', 'data-company="aapl" data-market="twse"'),
], ids=["wrong-date", "lost-price", "lost-ticker", "wrong-countdown", "false-publication", "wrong-market"])
def test_acceptance_oracle_rejects_deliberately_corrupted_reports(tmp_path, before, after):
    fixture, case = list(scenarios())[2]
    _, manifest = replay_case(tmp_path, fixture, case)
    html = Path(manifest["html"]).read_text(encoding="utf-8")
    assert before in html, "mutation must actually change the report"
    with pytest.raises(AssertionError):
        assert_exact_rows(html.replace(before, after), manifest)
