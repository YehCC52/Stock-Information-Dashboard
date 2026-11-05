#!/usr/bin/env python3
"""Generate isolated, deterministic multi-day reports for browser acceptance."""
import argparse
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "tests"))

from earnings_acceptance_cases import generate_browser_manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "output" / "report-acceptance")
    args = parser.parse_args()
    print(generate_browser_manifest(args.output.resolve()))
