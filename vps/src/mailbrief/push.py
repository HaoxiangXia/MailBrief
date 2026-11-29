"""Real push-and-ack entrypoint shared by cron, `/mail` and the HTTP trigger.

The lock is acquired before any queue request. If another run owns it, the
caller receives a `locked` result and nothing is fetched, pushed or acked.
Delivery is the pipeline's callback: render escaped HTML, send every chunk
sequentially, return a success receipt only after the last HTTP 200; the
pipeline then performs `/ack`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import ConfigError, Settings
from .briefing import BriefingRenderer
from .lock import ProcessLock, LockError
from .pipeline import DeliveryReceipt, Pipeline, RunStats
from .telegram import TelegramClient, TelegramError

logger = logging.getLogger(__name__)


@dataclass
class JobResult:
    status: str  # ok | locked | delivery_failed | ack_failed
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
        async with Pipeline(settings) as pipeline, TelegramClient(settings) as telegram:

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

    if stats.total == 0:
        return JobResult(status="ok", stats=stats)
    if stats.acked:
        return JobResult(status="ok", stats=stats)
    if stats.delivered:
        return JobResult(
            status="ack_failed",
            stats=stats,
            error=stats.ack_error or "ack_failed",
        )
    return JobResult(
        status="delivery_failed",
        stats=stats,
        error=stats.delivery_error or "delivery_failed",
    )


__all__ = ["JobResult", "run_once"]
