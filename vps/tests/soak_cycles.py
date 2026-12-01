"""Accelerated v3 soak driver used by scripts/soak_test.sh.

This is not a substitute for the required 7-day production soak. Each cycle
uses a fresh temporary state directory and drives the real `Pipeline` +
`Storage` with an in-memory mock source, a local OpenAI-compatible LLM double
and a local Telegram Bot API double. Checks per cycle:

- exactly one briefing is committed and one delivery succeeds;
- briefing ids are unique and match `YYYYMMDD_HHMMSS_<4 hex>`;
- no email body marker appears in captured stdout/stderr or in any file under
  the state directory (SQLite DB, WAL/SHM, token, lock, logs);
- the flock is released after the cycle;
- peak RSS is recorded.

The driver never prints a body marker; only a JSON summary is written.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import re
import resource
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

VPS_ROOT = Path(__file__).resolve().parents[1]
if str(VPS_ROOT) not in sys.path:
    sys.path.insert(0, str(VPS_ROOT))

from mailbrief.briefing import BriefingRenderer  # noqa: E402
from mailbrief.config import Settings  # noqa: E402
from mailbrief.lock import ProcessLock  # noqa: E402
from mailbrief.pipeline import DeliveryReceipt, Pipeline  # noqa: E402
from mailbrief.sources.base import EmailItem  # noqa: E402
from mailbrief.storage import Storage  # noqa: E402
from mailbrief.telegram import TelegramClient, TelegramError  # noqa: E402
from tests.support.mock_servers import MockLLM, MockTelegramAPI  # noqa: E402
from tests.support.mock_sources import MockSource, make_item  # noqa: E402

BRIEFING_ID_RE = re.compile(r"\d{8}_\d{6}_[0-9a-f]{4}")
BOT_TOKEN = "test-bot-token"
LLM_KEY = "test-llm-key"


def cycle_items(
    cycle: int, count: int
) -> tuple[tuple["EmailItem", ...], list[str]]:
    """Build unique items plus the body markers that must never leak."""
    items = []
    markers = []
    for index in range(count):
        marker = f"SOAK_SECRET_{cycle}_{index}_END"
        markers.append(marker)
        items.append(
            make_item(
                account="gmail",
                message_id=f"<soak-{cycle}-{index}@example>",
                subject=f"Soak cycle {cycle} item {index}",
                body_text=f"body {marker}",
                received_at=1_764_500_000 + cycle * 1000 + index,
            )
        )
    return tuple(items), markers


def make_settings(state: Path, llm: MockLLM, telegram: MockTelegramAPI) -> Settings:
    return Settings(
        llm_base_url=f"{llm.base_url}/v1",
        llm_api_key=LLM_KEY,
        llm_model="mock-model",
        data_dir=state,
        db_path=state / "mailbrief.db",
        outlook_token_path=state / "outlook_token.json",
        rules_path=VPS_ROOT / "rules.yaml",
        max_emails_per_run=100,
        llm_backoff_base=0.01,
        llm_timeout=15.0,
        telegram_bot_token=BOT_TOKEN,
        telegram_chat_id="42",
        telegram_api_base=telegram.base_url,
        telegram_timeout=15.0,
        lock_path=state / "mailbrief.lock",
        alert_cooldown_seconds=0,
    )


def make_delivery(renderer: BriefingRenderer, telegram: TelegramClient):
    async def delivery(draft) -> DeliveryReceipt:
        chunks = renderer.render_chunks(draft)
        try:
            await telegram.send_chunks(chunks)
        except TelegramError as exc:
            return DeliveryReceipt(ok=False, error=exc.reason)
        return DeliveryReceipt(
            ok=True,
            content_text=renderer.render_html(draft),
            push_channel="telegram",
            push_status="sent",
        )

    return delivery


def briefing_count(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM briefings").fetchone()
    return int(row[0])


def email_columns(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {str(row[1]) for row in conn.execute("PRAGMA table_info(emails)")}


def state_leaks(state: Path, markers: list[str]) -> list[str]:
    hits: list[str] = []
    needles = [marker.encode("utf-8") for marker in markers if marker]
    for path in state.rglob("*"):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for needle in needles:
            if needle in data:
                hits.append(str(path))
                break
    return hits


def marker_in(text: str, markers: list[str]) -> str | None:
    for marker in markers:
        if marker in text:
            return marker
    return None


async def run_cycle(
    cycle: int,
    mails_per_cycle: int,
    llm: MockLLM,
    telegram: MockTelegramAPI,
    seen_ids: set[str],
) -> dict[str, object]:
    state = Path(tempfile.mkdtemp(prefix=f"mailbrief-soak-{cycle}-"))
    items, markers = cycle_items(cycle, mails_per_cycle)
    source = MockSource(
        account="gmail",
        items=items,
        next_cursor=f"cursor-{cycle}",
        last_sync_at=1_764_500_000 + cycle * 1000,
    )
    settings = make_settings(state, llm, telegram)
    renderer = BriefingRenderer()
    failures: list[str] = []
    stats = None
    captured_out = io.StringIO()
    captured_err = io.StringIO()

    lock = ProcessLock(settings.lock_path)
    if not lock.acquire():
        failures.append("lock not acquired at cycle start")
    try:
        with contextlib.redirect_stdout(captured_out), contextlib.redirect_stderr(
            captured_err
        ):
            async with Pipeline(
                settings, Storage(settings.db_path), [source]
            ) as pipeline, TelegramClient(settings) as client:
                stats = await pipeline.run(
                    trigger_type="manual",
                    delivery=make_delivery(renderer, client),
                )
    except Exception as exc:  # the summary must report, not crash, a bad cycle
        failures.append(f"pipeline raised {type(exc).__name__}")
    finally:
        lock.release()

    if stats is not None:
        if not stats.delivered:
            failures.append("briefing not delivered")
        if not stats.committed:
            failures.append("briefing not committed")
        if stats.total != mails_per_cycle:
            failures.append(f"total {stats.total} != {mails_per_cycle}")
        if stats.summarized != mails_per_cycle:
            failures.append(f"summarized {stats.summarized} != {mails_per_cycle}")
    else:
        failures.append("pipeline produced no stats")

    if settings.db_path.exists():
        try:
            count = briefing_count(settings.db_path)
        except sqlite3.Error as exc:
            count = -1
            failures.append(f"briefing count failed: {type(exc).__name__}")
        if count != 1:
            failures.append(f"briefing count {count} != 1")
        if "body_text" in email_columns(settings.db_path):
            failures.append("emails table has a body_text column")
    else:
        failures.append("state database missing")

    briefing_id = stats.briefing_id if stats is not None else None
    if not briefing_id or not BRIEFING_ID_RE.fullmatch(briefing_id):
        failures.append(f"bad briefing id: {briefing_id!r}")
    elif briefing_id in seen_ids:
        failures.append(f"duplicate briefing id: {briefing_id}")
    else:
        seen_ids.add(briefing_id)

    for stream, text in (
        ("stdout", captured_out.getvalue()),
        ("stderr", captured_err.getvalue()),
    ):
        marker = marker_in(text, markers)
        if marker:
            failures.append(f"body marker reached {stream}")

    leaks = state_leaks(state, markers)
    if leaks:
        failures.append(f"body leak in {len(leaks)} state file(s)")

    probe = ProcessLock(settings.lock_path)
    try:
        if not probe.acquire():
            failures.append("lock not released after cycle")
    except Exception as exc:
        failures.append(f"lock probe raised {type(exc).__name__}")
    finally:
        probe.release()

    rss_kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    shutil.rmtree(state, ignore_errors=True)
    return {
        "cycle": cycle,
        "briefing_id": briefing_id,
        "leak_hits": len(leaks),
        "rss_kb": rss_kb,
        "failures": failures,
    }


async def run_soak(cycles: int, mails_per_cycle: int) -> int:
    llm = MockLLM(token=LLM_KEY, delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    seen_ids: set[str] = set()
    failures: list[str] = []
    max_rss_kb = 0
    leak_hits = 0
    briefings: list[str] = []
    executed_cycles = 0

    try:
        for cycle in range(cycles):
            executed_cycles += 1
            result = await run_cycle(
                cycle, mails_per_cycle, llm, telegram, seen_ids
            )
            max_rss_kb = max(max_rss_kb, int(result["rss_kb"]))
            leak_hits += int(result["leak_hits"])
            briefing_id = result["briefing_id"]
            if briefing_id:
                briefings.append(str(briefing_id))
            for failure in result["failures"]:
                failures.append(f"cycle {cycle}: {failure}")
            if result["failures"]:
                break
    finally:
        llm.close()
        telegram.close()

    summary = {
        "cycles": executed_cycles,
        "executed_cycles": executed_cycles,
        "requested_cycles": cycles,
        "mails_per_cycle": mails_per_cycle,
        "briefings": len(briefings),
        "unique_briefing_ids": len(set(briefings)),
        "telegram_calls": telegram.call_count,
        "max_peak_rss_kb": max_rss_kb,
        "body_markers": executed_cycles * mails_per_cycle,
        "leak_hits": leak_hits,
        "failures": failures,
        "status": "PASS" if not failures else "FAIL",
    }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cycles", type=int, default=50)
    parser.add_argument("--mails-per-cycle", type=int, default=10)
    args = parser.parse_args(argv)
    if args.cycles < 1 or args.mails_per_cycle < 1:
        parser.error("--cycles and --mails-per-cycle must be positive")
    return asyncio.run(run_soak(args.cycles, args.mails_per_cycle))


if __name__ == "__main__":
    raise SystemExit(main())
