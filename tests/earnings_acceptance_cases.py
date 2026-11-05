"""Replay frozen evidence through the real offline runner, SQLite and templates.

Expected values are authored in JSON, never calculated with production date or
display helpers. The same manifest drives Python assertions and browser checks.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import yaml

import stock_daily_research.runner as runner
from stock_daily_research.models import EarningsDate, ValuationSnapshot
from stock_daily_research.storage import init_db, save_earnings, save_valuation

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "earnings_acceptance.json"


def scenarios():
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    resolved = {}
    for case in fixture["cases"]:
        expected = dict(resolved.get(case.get("copy_expected"), {}))
        expected.update(case.get("expected", {}))
        expected.update(case.get("overrides", {}))
        resolved[case["id"]] = expected
        yield fixture, {**case, "expected": expected}


def replay_case(root: Path, fixture: dict, case: dict, *, reverse_insert=False):
    root.mkdir(parents=True, exist_ok=True)
    at = datetime.fromisoformat(case["at"])
    report_date = at.date()
    tickers = fixture["tickers"]
    config_path = root / "watchlist.yaml"
    config_path.write_text(yaml.safe_dump({
        "settings": {"report_timezone": "Asia/Taipei"},
        "tickers": [{k: v for k, v in {**t, "company_name": t["symbol"]}.items() if k != "price"} for t in tickers],
    }), encoding="utf-8")
    database = root / "test.sqlite3"
    with init_db(database) as conn:
        observations = list(fixture["observations"])
        if reverse_insert:
            observations.reverse()
        for symbol, when, session, source, retrieved in observations:
            source_url = fixture["evidence"].get(symbol)
            if source.startswith("公司IR") and source_url:
                source += " " + source_url
            save_earnings(conn, EarningsDate(symbol, symbol, date.fromisoformat(when), session,
                                            None, None, None, None, source, datetime.fromisoformat(retrieved)))
        for ticker in tickers:
            save_valuation(conn, ValuationSnapshot(
                ticker["symbol"], report_date, "Synthetic acceptance prices (not market data)",
                {"last_close": ticker["price"], "previous_close": ticker["price"],
                 "rsi_14": 50.0, "price_history_as_of_date": report_date.isoformat()}, at,
            ))
        conn.commit()

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz is not None else at.replace(tzinfo=None)

    with (
        patch.object(runner, "datetime", FrozenDateTime),
        patch.object(runner, "get_or_create_local_api_token", return_value="acceptance-only"),
        patch("requests.sessions.Session.request", side_effect=AssertionError("offline replay attempted network")),
    ):
        report = runner.run_daily(
            config_path=config_path, report_date=report_date, output_dir=root / "reports",
            db_path=database, offline=True, strict_integrity=True,
            fetch_news=False, fetch_macro=False, fetch_taiwan_data=False, progress=False,
        )
    html_path = root / "reports" / str(report_date.year) / f"{report_date.month:02d}" / f"{report_date}.html"
    expected_rows = {}
    for ticker in tickers:
        symbol = ticker["symbol"]
        active, label, detail, delta = case["expected"][symbol]
        expected_rows[symbol] = {
            "source_date": active, "label": label, "detail": detail, "delta": delta,
            "price": f"{ticker['price']:.2f}", "market": ticker["market"],
        }
    return report, {"id": case["id"], "at": case["at"], "html": str(html_path.resolve()), "rows": expected_rows}


def generate_browser_manifest(output: Path) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    cases = []
    for fixture, case in scenarios():
        _, manifest = replay_case(output / case["id"], fixture, case)
        cases.append(manifest)
    path = output / "manifest.json"
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
