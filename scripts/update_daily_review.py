#!/usr/bin/env python3
"""Publish a Codex reading review against an explicitly verified daily input."""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from stock_daily_research.daily_journal import publish_daily_review
from stock_daily_research.report import report_output_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="補上已閱讀報表的 Daily 解讀")
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--review-file", required=True, type=Path, help="UTF-8 純文字解讀檔")
    parser.add_argument("--fingerprint", required=True, help="閱讀前從 daily.json 記下的 fingerprint")
    args = parser.parse_args()
    directory = report_output_dir(args.output_dir, args.date)
    publish_daily_review(directory, args.date, args.review_file.read_text(encoding="utf-8"), args.fingerprint)
    print(f"已更新 Daily 解讀：{directory / (args.date.isoformat() + '-daily.html')}")


if __name__ == "__main__":
    main()
