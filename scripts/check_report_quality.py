#!/usr/bin/env python3
"""Run Python tests and exact multi-day browser acceptance as one local gate."""
from pathlib import Path
import argparse
import shutil
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", help="Node executable (auto-detected by default)")
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "output" / "report-acceptance",
                        help="Isolated browser acceptance output directory")
    args = parser.parse_args()
    bundled_node = Path("/Users/ycc/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node")
    node = args.node or shutil.which("node") or (str(bundled_node) if bundled_node.is_file() else None)
    if not node:
        parser.error("Node is required; no browser verification was performed")
    commands = [
        [sys.executable, "-m", "pytest", "tests/", "-q"],
        [sys.executable, "scripts/build_report_acceptance.py", "--output", str(args.output.resolve())],
        [node, "scripts/verify_report_browser.cjs", "--manifest", str(args.output.resolve() / "manifest.json"), "--prove-oracle"],
    ]
    for command in commands:
        completed = subprocess.run(command, cwd=PROJECT_ROOT, check=False)
        if completed.returncode:
            return completed.returncode
    print("完整驗收通過：Python、跨日重播、確切瀏覽器數值、刻意錯誤攔截。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
