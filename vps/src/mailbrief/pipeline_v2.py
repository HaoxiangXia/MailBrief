"""v2 pipeline: pull sources -> pre-dedupe -> LLM -> Telegram -> one SQLite commit."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from .config import Settings
from .folding import plan_storm
from .models import EmailRow
from .pipeline import (
    BriefingDraft,
    DeliveryFn,
    Pipeline,
    RunStats,
    _Candidate,
    _Prepared,
    make_briefing_id,
)
from .rules_engine import RulesStore
from .sources.base import EmailItem, Source, fetch_safely
from .storage import BriefingRecord, EmailRecord, Storage, SyncCursor

logger = logging.getLogger(__name__)


class _NullWorker:
    async def close(self) -> None:
        return None


class PipelineV2(Pipeline):
    """Pull-based pipeline; the local SQLite commit replaces Worker `/ack`."""

    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        sources: tuple[Source, ...] | list[Source],
        *,
        rules_store: RulesStore | None = None,
        llm: Any | None = None,
        clock=time.time,
    ):
        super().__init__(
            settings,
            rules_store=rules_store,
            worker=_NullWorker(),  # v1 run path is unused
            llm=llm,
        )
        self.storage = storage
        self.sources = tuple(sources)
        self._clock = clock

    async def close(self) -> None:
        await super().close()
        self.storage.close()

    async def _fetch_sources(
        self, stats: RunStats
    ) -> list[tuple[Source, Any]]:
        results: list[tuple[Source, Any]] = []
        for source in self.sources:
            cursor = self.storage.get_cursor(source.account)
            result = await fetch_safely(
                source,
                cursor.cursor_value if cursor else None,
                uidvalidity=cursor.uidvalidity if cursor else None,
                last_sync_at=cursor.last_sync_at if cursor else None,
            )
            results.append((source, result))
            if result.error:
                logger.warning("source %s failed: %s", source.account, result.error)
                stats.source_errors.append(f"{source.account}: {result.error}")
        return results

    def _new_rows(
        self, results: list[tuple[Source, Any]]
    ) -> list[EmailRow]:
        items: list[EmailItem] = []
        for _source, result in results:
            if result.ok:
                items.extend(result.items)
        known = self.storage.existing_message_ids(
            item.message_id for item in items if item.message_id
        )
        seen = set(known)
        rows: list[EmailRow] = []
        for item in items:
            if not item.message_id or item.message_id in seen:
                continue
            seen.add(item.message_id)
            rows.append(
                EmailRow(
                    id=uuid.uuid4().hex,
                    message_id=item.message_id,
                    source_account=item.account,
                    from_addr=item.from_addr,
                    from_name=item.from_name,
                    to_addr=", ".join(item.to_addrs),
                    subject=item.subject,
                    body_text=item.body_text,
                    body_format=item.body_format,  # type: ignore[arg-type]
                    is_truncated=0,
                    has_attachments=int(bool(item.attachment_names)),
                    attachment_names=json.dumps(
                        list(item.attachment_names), ensure_ascii=False
                    ),
                    received_at=item.received_at,
                    status="pending",
                    # v2 LLM retries happen in-run; a failed item is already
                    # a dead letter and must be shown in the briefing.
                    retry_count=2,
                )
            )
        return rows

    def _cursors(
        self, results: list[tuple[Source, Any]], *, advance: bool
    ) -> list[SyncCursor]:
        if not advance:
            return []
        now = int(self._clock())
        cursors: list[SyncCursor] = []
        for source, result in results:
            if not result.ok or result.next_cursor is None:
                continue
            cursors.append(
                SyncCursor(
                    account=source.account,
                    protocol=source.protocol,
                    cursor_value=result.next_cursor,
                    uidvalidity=result.uidvalidity,
                    last_sync_at=result.last_sync_at or now,
                    updated_at=now,
                )
            )
        return cursors

    def _email_records(
        self, prepared: list[_Prepared], briefing_id: str
    ) -> list[EmailRecord]:
        now = int(self._clock())
        records: list[EmailRecord] = []
        for item in prepared:
            row = item.row
            records.append(
                EmailRecord(
                    id=row.id,
                    message_id=row.message_id or row.id,
                    source_account=row.source_account,
                    from_addr=row.from_addr,
                    from_name=item.from_name,
                    subject=item.display_subject or item.original_subject or None,
                    has_attachments=bool(row.has_attachments),
                    attachment_names=tuple(row.attachments),
                    received_at=row.received_at,
                    status=item.status,
                    category=item.category,
                    ai_summary=item.summary,
                    briefing_id=briefing_id,
                    processed_at=now,
                )
            )
        return records

    async def run(
        self,
        *,
        trigger_type: str = "cron",
        delivery: DeliveryFn | None = None,
        briefing_id: str | None = None,
        limit: int | None = None,
    ) -> RunStats:
        rules = self.rules_store.load()
        stats = RunStats()
        results = await self._fetch_sources(stats)
        rows = self._new_rows(results)
        truncated = False
        if limit is not None and len(rows) > limit:
            rows = rows[:limit]
            truncated = True
        stats.total = len(rows)

        if not rows and not stats.source_errors:
            if delivery is not None:
                self.storage.save_cursors(
                    self._cursors(results, advance=not truncated)
                )
            return stats

        prepared: list[_Prepared] = []
        candidates: list[_Candidate] = []
        for row in rows:
            item = self._prepare(row, rules)
            if item.status == "pending":
                candidates.append(
                    _Candidate(
                        prepared_index=len(prepared),
                        from_addr=row.from_addr,
                        subject=item.original_subject,
                        received_at=row.received_at,
                        from_name=item.from_name,
                        llm_subject=item.llm_subject,
                        llm_body=item.llm_body,
                    )
                )
            prepared.append(item)

        for item in prepared:
            if item.status == "skipped_noise":
                stats.noise += 1
            elif item.status == "skipped_privacy":
                stats.privacy += 1

        plan = plan_storm(candidates, rules)
        stats.llm_representatives = len(plan.representatives)
        tasks = [self._summarize(candidates[index]) for index in plan.representatives]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
        self._apply_results(
            prepared,
            candidates,
            plan.representatives,
            plan.group_members,
            plan.group_sizes,
            outcomes,
            rules,
            stats,
        )
        for item in prepared:
            if item.status == "summarized":
                stats.summarized += 1
            elif item.status == "failed":
                stats.failed += 1

        briefing_id = briefing_id or make_briefing_id()
        stats.briefing_id = briefing_id
        draft = self._draft(prepared, stats, trigger_type, briefing_id)
        draft.source_errors = list(stats.source_errors)

        if delivery is None:
            return stats
        try:
            receipt = await delivery(draft)
        except Exception as exc:
            stats.delivery_error = f"delivery_exception:{type(exc).__name__}"
            return stats
        if not receipt.ok or receipt.push_status != "sent":
            stats.delivery_error = receipt.error or "delivery_not_ok"
            return stats

        stats.delivered = True
        now = int(self._clock())
        briefing = BriefingRecord(
            id=briefing_id,
            trigger_type=trigger_type,
            total_count=stats.total,
            summarized_count=stats.summarized,
            privacy_skipped_count=stats.privacy,
            noise_skipped_count=stats.noise,
            failed_count=stats.failed,
            content_text=receipt.content_text,
            push_channel=receipt.push_channel or "telegram",
            push_status="sent",
            created_at=now,
        )
        try:
            self.storage.commit(
                briefing,
                self._email_records(prepared, briefing_id),
                self._cursors(results, advance=not truncated),
            )
            stats.acked = True
        except Exception as exc:
            stats.ack_error = f"storage_commit:{type(exc).__name__}"
        return stats


__all__ = ["PipelineV2"]
