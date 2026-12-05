"""Inspect local 10MA runs and make an SQLite backup without network access."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from .storage import backup_database


def main() -> int:
    parser = argparse.ArgumentParser(description="檢查美股 10MA 紀錄或備份本機資料庫")
    subcommands = parser.add_subparsers(dest="command", required=True)
    backup = subcommands.add_parser("backup", help="使用 SQLite 線上備份建立新檔")
    backup.add_argument("--db", default="data/stock_daily.sqlite3")
    backup.add_argument("--output", required=True)
    inspect = subcommands.add_parser("inspect", help="列出已保存的最近一次 10MA 狀態")
    inspect.add_argument("--db", default="data/stock_daily.sqlite3")
    inspect.add_argument("--report-date", help="台北報表日期 YYYY-MM-DD；預設為最近一次")
    args = parser.parse_args()
    database = Path(args.db).resolve()
    if not database.is_file():
        parser.error(f"資料庫不存在：{database}")
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
        if args.command == "backup":
            print(f"已備份：{backup_database(conn, args.output)}")
            return 0
        try:
            if args.report_date:
                row = conn.execute("SELECT results_json FROM sma10_runs WHERE report_date=? ORDER BY generated_at DESC, rowid DESC LIMIT 1", (args.report_date,)).fetchone()
            else:
                row = conn.execute("SELECT results_json FROM sma10_runs ORDER BY generated_at DESC, rowid DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            row = None
        if row is None:
            print("尚無 10MA 執行紀錄。")
            return 1
        result = json.loads(row[0])
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
