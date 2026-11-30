"""MailBrief CLI: the cron/manual push-and-ack entrypoint.

`python -m mailbrief.cli --once` (and `... run`) fetch the queue, process it,
push through Telegram and only then `/ack`. `--dry-run` keeps the Phase 2
diagnostic behaviour (no push, no ack). The process lock is acquired inside
the job so cron, `/mail` and the HTTP trigger cannot overlap.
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
from .pipeline import Pipeline
from .pipeline_v2 import PipelineV2
from .push import JobResult, build_sources, run_once
from .storage import Storage
from .rules_engine import RuleLoadError
from .sources.outlook_auth import (
    CONSUMERS_AUTHORITY,
    OutlookAuthRequired,
    OutlookTokenCache,
)
from .worker_api import WorkerAPIError

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_LOCKED = 3
EXIT_DELIVERY = 4
EXIT_ACK = 5


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mailbrief")
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one push-and-ack job (cron/manual entrypoint)",
    )
    parser.add_argument("--trigger", choices=("cron", "manual"), default="cron")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--briefing-id", default=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch/process only; no push, no ack (Phase 2 diagnostic)",
    )
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="run one push-and-ack job")
    run.add_argument("--trigger", choices=("cron", "manual"), default="cron")
    run.add_argument("--limit", type=int, default=None)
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
    data_dir = Path(
        _env("MAILBRIEF_DATA_DIR") or str(PACKAGE_ROOT / "data")
    )
    token_path = Path(
        _env("OUTLOOK_TOKEN_PATH") or str(data_dir / "outlook_token.json")
    )
    authority = _env("OUTLOOK_AUTHORITY") or CONSUMERS_AUTHORITY
    try:
        cache = OutlookTokenCache(client_id, token_path, authority=authority)
        cache.device_code_login()
    except OutlookAuthRequired as exc:
        print(f"mailbrief: Outlook authorization failed: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    print(f"mailbrief: Outlook token cached at {token_path}")
    return EXIT_OK


def _exit_code(result: JobResult) -> int:
    if result.status == "locked":
        return EXIT_LOCKED
    if result.status == "delivery_failed":
        return EXIT_DELIVERY
    if result.status == "ack_failed":
        return EXIT_ACK
    return EXIT_OK


async def _run_dry(
    settings: Settings,
    *,
    trigger: str,
    limit: int | None,
    briefing_id: str | None,
) -> int:
    sources = build_sources(settings)
    pipeline = (
        PipelineV2(settings, Storage(settings.db_path), sources)
        if sources
        else Pipeline(settings)
    )
    try:
        stats = await pipeline.run(
            trigger_type=trigger,  # type: ignore[arg-type]
            delivery=None,
            briefing_id=briefing_id,
            limit=limit,
        )
    finally:
        await pipeline.close()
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
    except (ConfigError, RuleLoadError, WorkerAPIError, LLMError) as exc:
        print(f"mailbrief: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
