"""MailBrief CLI: the cron/manual push entrypoint.

`python -m mailbrief.cli --once` (and `... run`) pull every configured source,
process in memory, push through Telegram and only then commit locally.
`--dry-run` fetches and processes with no delivery and no local commit. The
process lock is acquired inside the job so cron, `/mail` and the HTTP trigger
cannot overlap.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .config import ConfigError, PACKAGE_ROOT, Settings, _env
from .llm import LLMError
from .lock import LockError, ProcessLock
from .pipeline import Pipeline
from .push import JobResult, build_sources, run_once
from .rules_engine import RuleLoadError
from .sources.outlook_auth import (
    CONSUMERS_AUTHORITY,
    OutlookAuthRequired,
    OutlookTokenCache,
)
from .storage import Storage

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_LOCKED = 3
EXIT_DELIVERY = 4
EXIT_COMMIT = 5


def _positive_limit(value: str) -> int:
    limit = int(value)
    if limit <= 0:
        raise argparse.ArgumentTypeError("--limit must be positive")
    return limit


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mailbrief")
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one push job (cron/manual entrypoint)",
    )
    parser.add_argument("--trigger", choices=("cron", "manual"), default="cron")
    parser.add_argument("--limit", type=_positive_limit, default=None)
    parser.add_argument("--briefing-id", default=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch/process only; no delivery, no local commit",
    )
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="run one push job")
    run.add_argument("--trigger", choices=("cron", "manual"), default="cron")
    run.add_argument("--limit", type=_positive_limit, default=None)
    run.add_argument("--briefing-id", default=None)
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser(
        "auth-outlook",
        help="authorize Outlook.com with device code and cache the token",
    )
    return parser


def _auth_outlook() -> int:
    client_id = (os.environ.get("OUTLOOK_CLIENT_ID") or "").strip()
    if not client_id:
        print(
            "mailbrief: OUTLOOK_CLIENT_ID is not set; create an Entra app "
            "registration for personal Microsoft accounts",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    state_raw = _env("MAILBRIEF_STATE_DIR")
    state_dir = Path(state_raw) if state_raw else None
    data_raw = _env("MAILBRIEF_DATA_DIR")
    data_dir = Path(data_raw) if data_raw else (state_dir or PACKAGE_ROOT / "data")
    token_raw = _env("OUTLOOK_TOKEN_PATH")
    token_path = Path(token_raw) if token_raw else data_dir / "outlook_token.json"
    authority = _env("OUTLOOK_AUTHORITY") or CONSUMERS_AUTHORITY
    lock = ProcessLock(token_path.parent / "outlook-token.lock")
    try:
        token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not lock.acquire():
            return EXIT_LOCKED
        cache = OutlookTokenCache(client_id, token_path, authority=authority)
        cache.device_code_login()
    except (LockError, OSError, OutlookAuthRequired) as exc:
        print(f"mailbrief: Outlook authorization failed: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    finally:
        lock.release()
    print(f"mailbrief: Outlook token cached at {token_path}")
    return EXIT_OK


def _exit_code(result: JobResult) -> int:
    if result.status == "locked":
        return EXIT_LOCKED
    if result.status == "delivery_failed":
        return EXIT_DELIVERY
    if result.status == "commit_failed":
        return EXIT_COMMIT
    return EXIT_OK


async def _run_dry(
    settings: Settings,
    *,
    trigger: str,
    limit: int | None,
    briefing_id: str | None,
) -> int:
    lock = ProcessLock(settings.lock_path)
    try:
        acquired = lock.acquire()
    except LockError as exc:
        raise ConfigError(str(exc)) from exc
    if not acquired:
        return EXIT_LOCKED
    try:
        sources = build_sources(settings)
        async with Pipeline(settings, Storage(settings.db_path), sources) as pipeline:
            stats = await pipeline.run(
                trigger_type=trigger,
                delivery=None,
                briefing_id=briefing_id,
                limit=limit,
            )
    finally:
        lock.release()
    print(json.dumps(stats.as_dict(), ensure_ascii=False, sort_keys=True))
    return EXIT_OK


def _run_real(
    settings: Settings,
    *,
    trigger: str,
    limit: int | None,
    briefing_id: str | None,
) -> int:
    result = asyncio.run(
        run_once(
            settings,
            trigger_type=trigger,
            limit=limit,
            briefing_id=briefing_id,
        )
    )
    print(json.dumps(result.as_dict(), ensure_ascii=False, sort_keys=True))
    return _exit_code(result)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.once and not args.command:
        parser.print_help()
        return EXIT_CONFIG
    if args.command == "auth-outlook":
        return _auth_outlook()
    if args.command == "run":
        trigger = args.trigger
        limit = args.limit
        briefing_id = args.briefing_id
        dry_run = args.dry_run
    else:
        trigger = args.trigger
        limit = args.limit
        briefing_id = args.briefing_id
        dry_run = args.dry_run
    try:
        settings = Settings.from_env()
        if dry_run:
            return asyncio.run(
                _run_dry(
                    settings,
                    trigger=trigger,
                    limit=limit,
                    briefing_id=briefing_id,
                )
            )
        return _run_real(
            settings,
            trigger=trigger,
            limit=limit,
            briefing_id=briefing_id,
        )
    except (ConfigError, RuleLoadError, LLMError) as exc:
        print(f"mailbrief: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
