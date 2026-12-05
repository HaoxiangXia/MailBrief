"""Single pull-based pipeline: sources -> dedupe -> rules -> redact -> LLM ->
delivery -> one local SQLite commit.

Bodies never leave memory and are never written to disk. The pipeline only
commits `briefings`, `emails` metadata and per-source cursors after every
delivery chunk reported success; a failed delivery or local commit leaves the
cursors untouched so the next run re-fetches the same messages (deduplicated
by `message_id`).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import Settings
from .folding import plan_storm
from .headers import decode_from_name, decode_header_value
from .html_text import html_to_text, plain_text
from .llm import BatchItemSummary, LLMClient, LLMError
from .models import ActionChecklistItem, LLMResult
from .redaction import Redactor, budget_from_rules, mask_privacy_subject
from .rules_engine import Rules, RulesStore, classify_with_reason
from .sources.base import EmailItem, Source, SourceFetchResult, fetch_safely
from .storage import (
    BriefingRecord,
    EmailRecord,
    Storage,
    SyncCursor,
    serialize_ai_summary,
)

logger = logging.getLogger(__name__)

# `runtime_state` key holding the last pushed source-error fingerprint.
ALERT_STATE_KEY = "source_alert_fingerprint"


@dataclass
class DisplayItem:
    id: str
    source_account: str
    from_addr: str
    from_name: str
    subject: str
    status: str
    category: str | None
    summary_points: list[str]
    action_item: str | None
    deadline: str | None
    received_at: int
    has_attachments: bool
    attachment_names: list[str]
    is_truncated: bool
    folded_count: int = 1
    failure_reason: str | None = None
    retry_count: int = 0
    retry_exhausted: bool = False
    retry_limit: int = 3


@dataclass
class BriefingDraft:
    id: str
    trigger_type: str
    total_count: int
    summarized_count: int
    privacy_skipped_count: int
    noise_skipped_count: int
    failed_count: int
    items: list[DisplayItem] = field(default_factory=list)
    source_errors: list[str] = field(default_factory=list)
    overview: str = ""
    action_items: list[ActionChecklistItem] = field(default_factory=list)
    display_timezone: str = "Asia/Shanghai"
    noise_reasons: dict[str, int] = field(default_factory=dict)
    retry_rounds: int = 3


@dataclass
class DeliveryReceipt:
    ok: bool
    content_text: str = ""
    push_channel: str = "test"
    push_status: str = "sent"
    error: str | None = None


DeliveryFn = Callable[[BriefingDraft], Awaitable[DeliveryReceipt]]


@dataclass
class RunStats:
    total: int = 0
    summarized: int = 0
    privacy: int = 0
    noise: int = 0
    failed: int = 0
    retried: int = 0
    retry_exhausted: int = 0
    folded_groups: int = 0
    folded_emails: int = 0
    llm_representatives: int = 0
    delivered: bool = False
    committed: bool = False
    briefing_id: str | None = None
    delivery_error: str | None = None
    commit_error: str | None = None
    source_errors: list[str] = field(default_factory=list)
    alert_suppressed: bool = False
    batch_overview_fallback: bool = False
    noise_reasons: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "summarized": self.summarized,
            "privacy": self.privacy,
            "noise": self.noise,
            "failed": self.failed,
            "retried": self.retried,
            "retry_exhausted": self.retry_exhausted,
            "folded_groups": self.folded_groups,
            "folded_emails": self.folded_emails,
            "llm_representatives": self.llm_representatives,
            "delivered": self.delivered,
            "committed": self.committed,
            "briefing_id": self.briefing_id,
            "delivery_error": self.delivery_error,
            "commit_error": self.commit_error,
            "source_errors": self.source_errors,
            "alert_suppressed": self.alert_suppressed,
            "batch_overview_fallback": self.batch_overview_fallback,
            "noise_reasons": self.noise_reasons,
        }


@dataclass
class _Prepared:
    item: EmailItem
    row_id: str
    from_name: str
    original_subject: str
    display_subject: str
    attachment_names: tuple[str, ...]
    status: str
    category: str | None
    summary_points: list[str] = field(default_factory=list)
    action_item: str | None = None
    deadline: str | None = None
    failure_reason: str | None = None
    llm_subject: str = ""
    llm_body: str = ""
    folded_count: int = 1
    is_folded_member: bool = False
    noise_reason: str | None = None
    retry_record: EmailRecord | None = None
    retry_count: int = 0
    persisted_status: str = ""
    retry_exhausted: bool = False


@dataclass
class _Candidate:
    prepared_index: int
    from_addr: str
    subject: str | None
    received_at: int
    from_name: str
    llm_subject: str
    llm_body: str


def make_briefing_id(now: datetime | None = None, suffix: str | None = None) -> str:
    """PRD §4 format: YYYYMMDD_HHMMSS_<4 hex>."""
    moment = now or datetime.now()
    return f"{moment.strftime('%Y%m%d_%H%M%S')}_{suffix or secrets.token_hex(2)}"


class Pipeline:
    """The only pipeline: pull, process, deliver, then commit once."""

    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        sources: tuple[Source, ...] | list[Source],
        *,
        rules_store: RulesStore | None = None,
        llm: LLMClient | Any | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.settings = settings
        self.storage = storage
        self.sources = tuple(sources)
        self.rules_store = rules_store or RulesStore(settings.rules_path)
        self._llm = llm or LLMClient(settings)
        self._owns_llm = llm is None
        self._clock = clock
        self._closed = False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_llm:
            await self._llm.close()
        self.storage.close()

    async def __aenter__(self) -> "Pipeline":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    # -- preparation -----------------------------------------------------

    def _prepare(
        self,
        item: EmailItem,
        rules: Rules,
        *,
        retry_record: EmailRecord | None = None,
    ) -> _Prepared:
        original_subject = decode_header_value(item.subject)
        from_name = decode_from_name(item.from_name, item.from_addr)
        if item.body_format == "html":
            body = html_to_text(item.body_text)
        else:
            body = plain_text(item.body_text)

        label, match_reason = classify_with_reason(
            rules, item.from_addr, original_subject, body
        )
        redactor = Redactor(rules)
        llm_subject = llm_body = ""
        if label == "noise":
            display_subject = ""
            status = "skipped_noise"
        elif label == "privacy":
            display_subject = mask_privacy_subject(original_subject)
            status = "skipped_privacy"
        else:
            display_subject = llm_subject = redactor.redact(original_subject)
            llm_body = budget_from_rules(redactor.redact(body), rules)
            status = "pending"
        return _Prepared(
            item=item,
            row_id=retry_record.id if retry_record else uuid.uuid4().hex,
            from_name=redactor.redact(from_name),
            original_subject=original_subject,
            display_subject=display_subject,
            attachment_names=tuple(redactor.redact(name) for name in item.attachment_names),
            status=status,
            category=label,
            llm_subject=llm_subject,
            llm_body=llm_body,
            noise_reason=match_reason if label == "noise" else None,
            retry_record=retry_record,
            retry_count=retry_record.retry_count if retry_record else 0,
        )

    async def _summarize(self, candidate: _Candidate) -> LLMResult:
        return await self._llm.summarize(
            from_name=candidate.from_name,
            from_addr=candidate.from_addr,
            subject=candidate.llm_subject,
            body=candidate.llm_body,
        )

    def _apply_results(
        self,
        prepared: list[_Prepared],
        candidates: list[_Candidate],
        representatives: list[int],
        plan_members: dict[int, list[int]],
        group_sizes: dict[int, int],
        results: list[Any],
        rules: Rules,
        stats: RunStats,
    ) -> None:
        for candidate_index, outcome in zip(representatives, results):
            candidate = candidates[candidate_index]
            representative = candidate.prepared_index
            members = [
                candidates[i].prepared_index
                for i in plan_members.get(candidate_index, [candidate_index])
            ]
            size = group_sizes.get(candidate_index, 1)
            if isinstance(outcome, LLMResult):
                points = list(outcome.summary_points)
                if size > 1:
                    points[-1] = f"{points[-1]}{rules.annotation(size)}"
                for prepared_index in members:
                    item = prepared[prepared_index]
                    item.status = "summarized"
                    item.category = outcome.category
                    item.summary_points = list(points)
                    item.action_item = outcome.action_item
                    item.deadline = outcome.deadline
                    item.display_subject = item.llm_subject
                    if prepared_index != representative:
                        item.is_folded_member = True
                prepared[representative].folded_count = size
                if size > 1:
                    stats.folded_groups += 1
                    stats.folded_emails += size - 1
            else:
                reason = (
                    outcome.reason
                    if isinstance(outcome, LLMError)
                    else "llm_unexpected_error"
                )
                for prepared_index in members:
                    item = prepared[prepared_index]
                    item.status = "failed"
                    item.failure_reason = reason
                    item.category = None
                    item.summary_points = []
                    item.action_item = None
                    item.deadline = None
                    if prepared_index != representative:
                        item.is_folded_member = True
                prepared[representative].folded_count = size
                if size > 1:
                    stats.folded_groups += 1
                    stats.folded_emails += size - 1

    def _finalize_retry_state(
        self, prepared: list[_Prepared], stats: RunStats
    ) -> None:
        """Translate this run's outcome into persisted retry metadata."""
        rounds = max(1, self.settings.llm_retry_rounds)
        for prepared_item in prepared:
            record = prepared_item.retry_record
            if prepared_item.status == "failed":
                previous = record.retry_count if record else 0
                prepared_item.retry_count = previous + 1
                if prepared_item.retry_count >= rounds:
                    prepared_item.persisted_status = "permanently_failed"
                    prepared_item.retry_exhausted = True
                else:
                    prepared_item.persisted_status = "failed"
            else:
                prepared_item.persisted_status = prepared_item.status
                prepared_item.retry_count = record.retry_count if record else 0
            if prepared_item.retry_exhausted:
                stats.retry_exhausted += 1

    # -- stage 2 overview -------------------------------------------------

    def _batch_items(self, prepared: list[_Prepared]) -> list[BatchItemSummary]:
        """Summarized representatives only; folded members reuse the rep."""
        zone = ZoneInfo(self.settings.display_timezone)
        items: list[BatchItemSummary] = []
        for prepared_item in prepared:
            if (
                prepared_item.status != "summarized"
                or prepared_item.is_folded_member
            ):
                continue
            items.append(
                BatchItemSummary(
                    category=prepared_item.category or "info",
                    from_name=prepared_item.from_name,
                    from_addr=prepared_item.item.from_addr,
                    subject=prepared_item.display_subject,
                    local_time=datetime.fromtimestamp(
                        prepared_item.item.received_at, zone
                    ).strftime("%H:%M"),
                    summary_points=tuple(prepared_item.summary_points),
                    action_item=prepared_item.action_item,
                    deadline=prepared_item.deadline,
                )
            )
        return items

    @staticmethod
    def _local_action_items(
        prepared: list[_Prepared],
    ) -> list[ActionChecklistItem]:
        seen: set[tuple[str, str | None]] = set()
        items: list[ActionChecklistItem] = []
        for prepared_item in prepared:
            if (
                prepared_item.status != "summarized"
                or prepared_item.category != "action_required"
            ):
                continue
            task = (prepared_item.action_item or "").strip()
            if not task:
                continue
            key = (task, prepared_item.deadline)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                ActionChecklistItem(
                    task=task[:300],
                    deadline=prepared_item.deadline,
                    ref=(prepared_item.display_subject or "")[:200],
                )
            )
            if len(items) >= 30:
                break
        return items

    @staticmethod
    def _local_overview(prepared: list[_Prepared], stats: RunStats) -> str:
        counts = {"action_required": 0, "important": 0, "info": 0}
        for prepared_item in prepared:
            if (
                prepared_item.status == "summarized"
                and prepared_item.category in counts
            ):
                counts[prepared_item.category] += 1  # type: ignore[index]
        text = (
            f"本轮共 {stats.total} 封新邮件：待办 {counts['action_required']} 封、"
            f"重要 {counts['important']} 封、一般资讯 {counts['info']} 封"
        )
        if stats.privacy:
            text += f"，隐私跳过 {stats.privacy} 封"
        if stats.failed:
            text += f"，待重试 {stats.failed} 封"
        if stats.noise:
            text += f"，噪音过滤 {stats.noise} 封"
        return f"{text}。"

    @staticmethod
    def _empty_overview(stats: RunStats) -> str:
        if stats.total == 0:
            return "本轮没有新邮件。"
        if stats.noise > 0 and stats.privacy == 0 and stats.failed == 0:
            return f"本轮无重点新邮件，已过滤 {stats.noise} 封噪音邮件。"
        text = "本轮无重点新邮件"
        if stats.privacy:
            text += f"，隐私跳过 {stats.privacy} 封"
        if stats.failed:
            text += f"，待重试 {stats.failed} 封"
        if stats.noise:
            text += f"，噪音过滤 {stats.noise} 封"
        return f"{text}。"

    async def _stage_overview(
        self, prepared: list[_Prepared], stats: RunStats
    ) -> tuple[str, list[ActionChecklistItem]]:
        """One Stage 2 call when there is anything to synthesize.

        Any Stage 2 failure degrades to deterministic local text; it never
        marks emails failed or blocks delivery.
        """
        if stats.summarized == 0:
            return self._empty_overview(stats), []
        try:
            items = self._batch_items(prepared)
            batch = await self._llm.synthesize_batch(items)
        except Exception as exc:
            stats.batch_overview_fallback = True
            reason = exc.reason if isinstance(exc, LLMError) else type(exc).__name__
            logger.warning("stage2 batch overview failed: %s", reason)
        else:
            return batch.overview, list(batch.action_items) or self._local_action_items(prepared)
        return self._local_overview(prepared, stats), self._local_action_items(
            prepared
        )

    # -- sources and cursors --------------------------------------------

    async def _fetch_sources(
        self, stats: RunStats
    ) -> list[tuple[Source, SourceFetchResult]]:
        async def one(source: Source) -> tuple[Source, SourceFetchResult]:
            cursor = self.storage.get_cursor(source.account)
            result = await fetch_safely(
                source,
                cursor.cursor_value if cursor else None,
                uidvalidity=cursor.uidvalidity if cursor else None,
                last_sync_at=cursor.last_sync_at if cursor else None,
                max_items=self.settings.max_emails_per_run,
                known_message_id=self.storage.has_message_id,
            )
            return source, result

        fetched = await asyncio.gather(*(one(source) for source in self.sources))
        for source, result in fetched:
            if result.error:
                logger.warning("source %s failed: %s", source.account, result.error)
                stats.source_errors.append(f"{source.account}: {result.error}")
        return list(fetched)

    @staticmethod
    async def _call_source_fetch_item(
        source: Source, source_item_id: str
    ) -> EmailItem | None:
        """Call a source's re-fetch hook across supported public names."""
        method = None
        for name in (
            "fetch_item",
            "fetch_by_source_item_id",
            "fetch_by_item_id",
            "fetch_by_id",
            "refetch",
            "fetch_raw",
            "fetch_raw_email",
        ):
            candidate = getattr(source, name, None)
            if callable(candidate):
                method = candidate
                break
        if method is None:
            raise RuntimeError("source_does_not_support_refetch")
        result = method(source_item_id)
        if inspect.isawaitable(result):
            result = await result
        if result is None:
            return None
        if isinstance(result, EmailItem):
            return result
        # Accept a small wrapper such as RawEmail(source_item_id=..., item=...).
        item = getattr(result, "item", None)
        if isinstance(item, EmailItem):
            return item
        if getattr(result, "deleted", False):
            return None
        if hasattr(result, "message_id") and hasattr(result, "body_text"):
            return result
        return None

    async def _load_retries(
        self, stats: RunStats
    ) -> tuple[list[EmailItem], dict[str, EmailRecord], list[EmailRecord]]:
        """Re-fetch bodies for failed rows by `source_item_id`.

        Bodies stay in memory. Rows whose source/message no longer exists are
        returned as permanent updates; transient source errors leave the row
        untouched so a later run can retry it.
        """
        records = self.storage.failed_emails_to_retry(
            self.settings.llm_retry_rounds,
            limit=self.settings.max_emails_per_run,
        )
        if not records:
            return [], {}, []
        by_account = {source.account: source for source in self.sources}
        semaphore = asyncio.Semaphore(max(1, self.settings.llm_concurrency))
        permanent: list[EmailRecord] = []
        items: list[EmailItem] = []
        retry_by_message_id: dict[str, EmailRecord] = {}

        async def one(
            record: EmailRecord,
        ) -> tuple[EmailRecord, EmailItem | None, str | None]:
            source = by_account.get(record.source_account)
            if source is None or not record.source_item_id:
                return record, None, "source_item_missing"
            async with semaphore:
                try:
                    item = await self._call_source_fetch_item(
                        source, record.source_item_id
                    )
                except Exception as exc:
                    reason = getattr(exc, "reason", type(exc).__name__)
                    logger.warning(
                        "retry refetch failed for %s/%s: %s",
                        record.source_account,
                        record.message_id,
                        reason,
                    )
                    return record, None, "refetch_failed"
            return record, item, None

        results = await asyncio.gather(*(one(record) for record in records))
        for record, item, failure in results:
            if failure == "refetch_failed":
                continue
            if item is None or failure is not None:
                permanent.append(record)
                continue
            if item.message_id and item.message_id != record.message_id:
                # UIDVALIDITY reuse or a server returning another message:
                # never overwrite the original row with a different email.
                permanent.append(record)
                continue
            if record.message_id in retry_by_message_id:
                continue
            retry_by_message_id[record.message_id] = record
            items.append(item)
        stats.retried = len(items)
        return items, retry_by_message_id, permanent

    def _collect_new_items(
        self, fetched: list[tuple[Source, SourceFetchResult]]
    ) -> list[EmailItem]:
        items: list[EmailItem] = []
        for _source, result in fetched:
            if result.ok:
                items.extend(result.items)
        known = self.storage.existing_message_ids(
            item.message_id for item in items if item.message_id
        )
        seen = set(known)
        new_items: list[EmailItem] = []
        for item in items:
            if not item.message_id:
                logger.warning(
                    "skipping email without message_id from %s", item.account
                )
                continue
            if item.message_id in seen:
                continue
            seen.add(item.message_id)
            new_items.append(item)
        return new_items

    @staticmethod
    def _select(
        items: list[EmailItem], limit: int | None
    ) -> tuple[list[EmailItem], bool]:
        """Oldest first; `limit` cuts the tail and marks the batch truncated."""
        ordered = sorted(
            items,
            key=lambda item: (item.received_at, item.account, item.message_id),
        )
        if limit is not None and len(ordered) > max(0, limit):
            return ordered[: max(0, limit)], True
        return ordered, False

    def _cursors(
        self,
        fetched: list[tuple[Source, SourceFetchResult]],
        selected: list[EmailItem],
        new_ids: set[str],
        *,
        commit: bool,
    ) -> list[SyncCursor]:
        """Advance a source only when every new message from it was processed."""
        if not commit:
            return []
        now = int(self._clock())
        selected_ids = {item.message_id for item in selected}
        cursors: list[SyncCursor] = []
        for source, result in fetched:
            if not result.ok or result.next_cursor is None:
                continue
            source_new = {
                item.message_id
                for item in result.items
                if item.message_id and item.message_id in new_ids
            }
            if not source_new <= selected_ids:
                # `limit` cut at least one of this source's new messages.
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

    # -- drafts and commit ----------------------------------------------

    def _draft(
        self,
        prepared: list[_Prepared],
        stats: RunStats,
        trigger_type: str,
        briefing_id: str,
        overview: str,
        action_items: list[ActionChecklistItem],
    ) -> BriefingDraft:
        items: list[DisplayItem] = []
        for prepared_item in prepared:
            if prepared_item.status == "skipped_noise":
                continue
            if prepared_item.is_folded_member:
                continue
            item = prepared_item.item
            items.append(
                DisplayItem(
                    id=item.message_id,
                    source_account=item.account,
                    from_addr=item.from_addr,
                    from_name=prepared_item.from_name,
                    subject=prepared_item.display_subject
                    or prepared_item.original_subject,
                    status=prepared_item.status,
                    category=prepared_item.category,
                    summary_points=list(prepared_item.summary_points),
                    action_item=prepared_item.action_item,
                    deadline=prepared_item.deadline,
                    received_at=item.received_at,
                    has_attachments=bool(
                        item.has_attachments or item.attachment_names
                    ),
                    attachment_names=list(prepared_item.attachment_names),
                    is_truncated=bool(item.is_truncated),
                    folded_count=prepared_item.folded_count,
                    failure_reason=prepared_item.failure_reason,
                    retry_count=prepared_item.retry_count,
                    retry_exhausted=prepared_item.retry_exhausted,
                    retry_limit=self.settings.llm_retry_rounds,
                )
            )
        return BriefingDraft(
            id=briefing_id,
            trigger_type=trigger_type,
            total_count=stats.total,
            summarized_count=stats.summarized,
            privacy_skipped_count=stats.privacy,
            noise_skipped_count=stats.noise,
            failed_count=stats.failed,
            items=items,
            overview=overview,
            action_items=list(action_items),
            display_timezone=self.settings.display_timezone,
            noise_reasons=dict(stats.noise_reasons),
            retry_rounds=self.settings.llm_retry_rounds,
        )

    def _email_records(
        self, prepared: list[_Prepared], briefing_id: str
    ) -> list[EmailRecord]:
        now = int(self._clock())
        records: list[EmailRecord] = []
        for prepared_item in prepared:
            if prepared_item.retry_record is not None:
                continue
            item = prepared_item.item
            records.append(
                EmailRecord(
                    id=prepared_item.row_id,
                    message_id=item.message_id,
                    source_account=item.account,
                    source_item_id=item.source_item_id or item.source_uid,
                    from_addr=item.from_addr,
                    from_name=prepared_item.from_name,
                    subject=prepared_item.display_subject
                    or prepared_item.original_subject
                    or None,
                    has_attachments=bool(
                        item.has_attachments or item.attachment_names
                    ),
                    attachment_names=prepared_item.attachment_names,
                    received_at=item.received_at,
                    status=prepared_item.persisted_status or prepared_item.status,
                    retry_count=prepared_item.retry_count,
                    category=prepared_item.category,
                    ai_summary=serialize_ai_summary(
                        prepared_item.summary_points,
                        prepared_item.action_item,
                        prepared_item.deadline,
                    ),
                    briefing_id=briefing_id,
                    processed_at=now,
                )
            )
        return records

    def _retry_records(
        self, prepared: list[_Prepared], briefing_id: str
    ) -> list[EmailRecord]:
        now = int(self._clock())
        records: list[EmailRecord] = []
        for prepared_item in prepared:
            original = prepared_item.retry_record
            if original is None:
                continue
            records.append(
                replace(
                    original,
                    source_item_id=(
                        prepared_item.item.source_item_id
                        or prepared_item.item.source_uid
                        or original.source_item_id
                    ),
                    status=prepared_item.persisted_status or prepared_item.status,
                    retry_count=prepared_item.retry_count,
                    category=prepared_item.category,
                    ai_summary=serialize_ai_summary(
                        prepared_item.summary_points,
                        prepared_item.action_item,
                        prepared_item.deadline,
                    ),
                    briefing_id=briefing_id,
                    processed_at=now,
                )
            )
        return records

    @staticmethod
    def _permanent_retry_records(
        records: list[EmailRecord], briefing_id: str, now: int
    ) -> list[EmailRecord]:
        return [
            replace(
                record,
                status="permanently_failed",
                briefing_id=briefing_id,
                processed_at=now,
            )
            for record in records
        ]

    def _commit(
        self,
        stats: RunStats,
        prepared: list[_Prepared],
        cursors: list[SyncCursor],
        receipt: DeliveryReceipt,
        trigger_type: str,
        now: int,
        retry_updates: list[EmailRecord] | None = None,
    ) -> bool:
        briefing = BriefingRecord(
            id=stats.briefing_id or make_briefing_id(),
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
        stats.briefing_id = briefing.id
        updates = self._retry_records(prepared, briefing.id)
        if retry_updates:
            updates.extend(retry_updates)
        try:
            self.storage.commit(
                briefing,
                self._email_records(prepared, briefing.id),
                cursors,
                retry_updates=updates,
            )
        except Exception as exc:  # local state must never crash the bot loop
            stats.commit_error = f"storage_commit:{type(exc).__name__}"
            logger.warning("storage commit failed: %s", stats.commit_error)
            return False
        stats.committed = True
        return True

    # -- alert cooldown --------------------------------------------------

    @staticmethod
    def _fingerprint(stats: RunStats) -> str:
        return "\n".join(sorted(stats.source_errors))

    def _alert_due(self, fingerprint: str, now: int) -> bool:
        state = self.storage.get_runtime_state(ALERT_STATE_KEY)
        if state is None or state.value != fingerprint:
            return True
        return now - state.updated_at >= self.settings.alert_cooldown_seconds

    async def _deliver(
        self,
        delivery: DeliveryFn,
        draft: BriefingDraft,
        stats: RunStats,
    ) -> DeliveryReceipt | None:
        try:
            receipt = await delivery(draft)
        except Exception as exc:
            stats.delivery_error = f"delivery_exception:{type(exc).__name__}"
            return None
        if not receipt.ok or receipt.push_status != "sent":
            stats.delivery_error = receipt.error or "delivery_not_ok"
            return None
        return receipt

    # -- entrypoint ------------------------------------------------------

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
        fetched, retry_bundle = await asyncio.gather(
            self._fetch_sources(stats), self._load_retries(stats)
        )
        retry_items, retry_by_message_id, permanent_retries = retry_bundle
        new_items = self._collect_new_items(fetched)
        new_ids = {item.message_id for item in new_items}
        combined: dict[str, EmailItem] = {
            item.message_id: item for item in new_items if item.message_id
        }
        for item in retry_items:
            if item.message_id:
                combined[item.message_id] = item
        candidates_all = list(combined.values())
        effective_limit = (
            self.settings.max_emails_per_run
            if limit is None
            else min(limit, self.settings.max_emails_per_run)
        )
        selected, _truncated = self._select(candidates_all, effective_limit)
        stats.total = len(selected)
        stats.retried = sum(
            1
            for item in selected
            if item.message_id in retry_by_message_id
        )
        cursors = self._cursors(
            fetched, selected, new_ids, commit=delivery is not None
        )
        now = int(self._clock())
        fingerprint = self._fingerprint(stats)

        if not selected:
            if delivery is None:
                return stats
            # A run with only source errors is an alert; repeat alerts with an
            # unchanged fingerprint are suppressed inside the cooldown.
            if stats.source_errors and not self._alert_due(fingerprint, now):
                stats.alert_suppressed = True
                # Healthy sources still need their cursors persisted; only the
                # alert itself is suppressed.
                if cursors:
                    self.storage.save_cursors(cursors)
                logger.info("source alert suppressed by cooldown")
                return stats
            stats.briefing_id = briefing_id or make_briefing_id()
            permanent_updates = self._permanent_retry_records(
                permanent_retries, stats.briefing_id, now
            )
            draft = BriefingDraft(
                id=stats.briefing_id,
                trigger_type=trigger_type,
                total_count=0,
                summarized_count=0,
                privacy_skipped_count=0,
                noise_skipped_count=0,
                failed_count=0,
                source_errors=list(stats.source_errors),
                overview="" if stats.source_errors else self._empty_overview(stats),
                display_timezone=self.settings.display_timezone,
            )
            receipt = await self._deliver(delivery, draft, stats)
            if receipt is None:
                return stats
            stats.delivered = True
            committed = self._commit(
                stats,
                [],
                cursors,
                receipt,
                trigger_type,
                now,
                retry_updates=permanent_updates,
            )
            if committed and stats.source_errors:
                self.storage.set_runtime_state(
                    ALERT_STATE_KEY, fingerprint, updated_at=now
                )
            return stats

        prepared: list[_Prepared] = []
        candidates: list[_Candidate] = []
        for item in selected:
            prepared_item = self._prepare(
                item,
                rules,
                retry_record=retry_by_message_id.get(item.message_id),
            )
            if prepared_item.status == "pending":
                candidates.append(
                    _Candidate(
                        prepared_index=len(prepared),
                        from_addr=item.from_addr,
                        subject=prepared_item.original_subject,
                        received_at=item.received_at,
                        from_name=prepared_item.from_name,
                        llm_subject=prepared_item.llm_subject,
                        llm_body=prepared_item.llm_body,
                    )
                )
            prepared.append(prepared_item)

        for prepared_item in prepared:
            if prepared_item.status == "skipped_noise":
                stats.noise += 1
                if prepared_item.noise_reason:
                    stats.noise_reasons[prepared_item.noise_reason] = (
                        stats.noise_reasons.get(prepared_item.noise_reason, 0) + 1
                    )
            elif prepared_item.status == "skipped_privacy":
                stats.privacy += 1

        plan = plan_storm(candidates, rules)
        stats.llm_representatives = len(plan.representatives)
        tasks = [
            self._summarize(candidates[index]) for index in plan.representatives
        ]
        outcomes = (
            await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
        )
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
        self._finalize_retry_state(prepared, stats)
        for prepared_item in prepared:
            if prepared_item.status == "summarized":
                stats.summarized += 1
            elif prepared_item.status == "failed":
                stats.failed += 1

        overview, action_items = await self._stage_overview(prepared, stats)
        stats.briefing_id = briefing_id or make_briefing_id()
        draft = self._draft(
            prepared,
            stats,
            trigger_type,
            stats.briefing_id,
            overview,
            action_items,
        )
        draft.source_errors = list(stats.source_errors)
        permanent_updates = self._permanent_retry_records(
            permanent_retries, stats.briefing_id, now
        )

        if delivery is None:
            return stats

        receipt = await self._deliver(delivery, draft, stats)
        if receipt is None:
            return stats
        stats.delivered = True
        # Remember the alert fingerprint only after the local commit succeeds;
        # a failed commit must not suppress the next alert.
        if self._commit(
            stats,
            prepared,
            cursors,
            receipt,
            trigger_type,
            now,
            retry_updates=permanent_updates,
        ):
            self.storage.set_runtime_state(
                ALERT_STATE_KEY, fingerprint, updated_at=now
            )
        return stats


__all__ = [
    "ALERT_STATE_KEY",
    "BriefingDraft",
    "DeliveryFn",
    "DeliveryReceipt",
    "DisplayItem",
    "Pipeline",
    "RunStats",
    "make_briefing_id",
]
