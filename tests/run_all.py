"""Run every LivingArchive offline regression test in order.

Usage:
    python tests/run_all.py

Each test is a standalone script that prints a single ``*_OK`` marker and
exits non-zero on failure.  This runner keeps the output ordered and gives a
single pass/fail summary, which is what the release checklist needs.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def main() -> int:
    scripts = sorted(TESTS_DIR.glob("*_test.py"))
    if not scripts:
        print("no test scripts found", file=sys.stderr)
        return 1

    failed: list[str] = []
    for script in scripts:
        print(f"=== {script.name}", flush=True)
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(TESTS_DIR),
            text=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        output = (proc.stdout + proc.stderr).strip()
        if output:
            tail = output.splitlines()[-3:]
            print("\n".join(f"    {line}" for line in tail))
        if proc.returncode != 0:
            failed.append(script.name)
            print(f"    FAILED (exit {proc.returncode})")
        else:
            print("    ok")

    print()
    print(f"passed: {len(scripts) - len(failed)}/{len(scripts)}")
    if failed:
        print("failed: " + ", ".join(failed))
        return 1
    print("ALL_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
