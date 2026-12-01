"""Real push entrypoint shared by cron, `/mail` and the HTTP trigger.

There is no Worker fallback: at least one mailbox source must be configured.
The flock is acquired before any source is fetched; if another run owns it the
caller receives `locked` and nothing is pulled or pushed. Delivery renders
escaped HTML and sends every chunk sequentially; only after the last HTTP 200
does the pipeline write the briefing, email metadata and cursors in one local
SQLite transaction.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .briefing import BriefingRenderer
from .config import ConfigError, Settings
from .lock import LockError, ProcessLock
from .pipeline import DeliveryReceipt, Pipeline, RunStats
from .sources.base import Source, SourceError
from .sources.imap_client import ImapSource
from .sources.outlook_auth import OutlookAuthRequired, OutlookTokenCache
from .sources.outlook_graph import OutlookGraphSource
from .storage import Storage
from .telegram import TelegramClient, TelegramError

logger = logging.getLogger(__name__)


def build_sources(settings: Settings) -> list[Source]:
    sources: list[Source] = []
    if settings.outlook_client_id:
        cache = OutlookTokenCache(
            settings.outlook_client_id,
            settings.outlook_token_path,
            authority=settings.outlook_authority,
        )

        def token() -> str:
            try:
                return cache.access_token()
            except OutlookAuthRequired as exc:
                raise SourceError("outlook", "auth_expired") from exc

        sources.append(OutlookGraphSource(token))
    for account in settings.imap_accounts:
        sources.append(ImapSource(account))
    if not sources:
        raise ConfigError(
            "no email source configured: set OUTLOOK_CLIENT_ID or "
            "GMAIL_IMAP_USER/GMAIL_IMAP_PASSWORD or "
            "QQ_IMAP_USER/QQ_IMAP_PASSWORD"
        )
    return sources


@dataclass
class JobResult:
    # ok | locked | delivery_failed | commit_failed
    status: str
    stats: RunStats | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"status": self.status}
        if self.stats is not None:
            data.update(self.stats.as_dict())
        if self.error:
            data["error"] = self.error
        return data


async def run_once(
    settings: Settings,
    *,
    trigger_type: str = "cron",
    limit: int | None = None,
    briefing_id: str | None = None,
) -> JobResult:
    if not settings.telegram_configured():
        raise ConfigError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")

    lock = ProcessLock(settings.lock_path)
    try:
        acquired = lock.acquire()
    except LockError as exc:
        raise ConfigError(str(exc)) from exc
    if not acquired:
        logger.info("push: another run holds the lock; skipping")
        return JobResult(status="locked")

    try:
        renderer = BriefingRenderer()
        sources = build_sources(settings)
        pipeline_context = Pipeline(
            settings,
            Storage(settings.db_path),
            sources,
        )
        async with pipeline_context as pipeline, TelegramClient(settings) as telegram:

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

            stats = await pipeline.run(
                trigger_type=trigger_type,
                delivery=delivery,
                briefing_id=briefing_id,
                limit=limit,
            )
    finally:
        lock.release()

    if stats.alert_suppressed:
        return JobResult(status="ok", stats=stats)
    # A selected batch is never silent, including a pure-noise round: the
    # pipeline delivers and commits it, so `committed` below reports ok.
    if stats.total == 0 and not stats.source_errors:
        return JobResult(status="ok", stats=stats)
    if stats.committed:
        return JobResult(status="ok", stats=stats)
    if stats.delivered:
        return JobResult(
            status="commit_failed",
            stats=stats,
            error=stats.commit_error or "commit_failed",
        )
    return JobResult(
        status="delivery_failed",
        stats=stats,
        error=stats.delivery_error or "delivery_failed",
    )


__all__ = ["JobResult", "build_sources", "run_once"]
