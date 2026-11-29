"""Standalone zero-body-on-disk scan (Phase 2 evidence command).

Scans the repo (excluding intentionally persisted test fixtures) and, optionally,
recent temporary files for the exact secret strings present in the 20-mail
fixture corpus. It never prints a secret value, only a file path.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.helpers import (  # noqa: E402
    FIXTURES_DIR,
    load_fixture_rows,
    runtime_secret_values,
    scan_files_for_secrets,
)

VPS_ROOT = FIXTURES_DIR.parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(VPS_ROOT))
    parser.add_argument("--temp-dir", default=tempfile.gettempdir())
    parser.add_argument("--since", type=float, default=3600.0, help="temp mtime window seconds")
    parser.add_argument("--skip-temp", action="store_true")
    args = parser.parse_args(argv)

    rows = load_fixture_rows()
    secrets = runtime_secret_values(rows)
    exclude = {".venv", ".git", "__pycache__", ".pytest_cache", "fixtures", "node_modules"}
    hits = scan_files_for_secrets(
        [Path(args.root)], secrets, exclude_dirs=exclude
    )
    if not args.skip_temp:
        hits += scan_files_for_secrets(
            [Path(args.temp_dir)],
            secrets,
            exclude_dirs=exclude,
            modified_after=time.time() - args.since,
            max_bytes=1024 * 1024,
        )
    print(f"fixture_secret_values={len(secrets)} leak_hits={len(hits)}")
    for path, _secret in hits:
        print(f"LEAK {path}")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
