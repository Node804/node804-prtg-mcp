"""Run every repo check, report-only. Exit non-zero if any check fails.

    python scripts/check.py

Runs, in order: ruff lint, ruff format check, mypy (strict), pytest. Nothing is
rewritten; to fix lint/format issues run ``ruff check --fix .`` then
``ruff format .`` and re-run this script. All checks run even after a failure,
so one run shows every problem. pytest exits non-zero (code 5) when it
collects no tests, so an empty test discovery fails the run.
"""

from __future__ import annotations

import subprocess
import sys
import time

CHECKS: list[tuple[str, list[str]]] = [
    ("lint", ["ruff", "check", "."]),
    ("format", ["ruff", "format", "--check", "."]),
    ("types", ["mypy", "src"]),
    ("tests", ["pytest", "-v", "-m", "not integration"]),
]


def main() -> int:
    results: list[tuple[str, int, float]] = []
    for name, args in CHECKS:
        print(f"\n=== {name}: {' '.join(args)}", flush=True)
        started = time.monotonic()
        code = subprocess.call([sys.executable, "-m", *args])
        results.append((name, code, time.monotonic() - started))

    print("\n=== summary")
    for name, code, seconds in results:
        print(f"  {'PASS' if code == 0 else 'FAIL'}  {name:<7} exit={code}  {seconds:.1f}s")
    failed = [name for name, code, _ in results if code != 0]
    if failed:
        print(f"\nFAILED: {', '.join(failed)}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
