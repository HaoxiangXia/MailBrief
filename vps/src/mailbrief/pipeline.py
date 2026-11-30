"""Processing pipeline: queue -> clean -> rules -> redact -> fold -> LLM -> ack.

The pipeline never writes a body anywhere. It holds decoded/redacted text in
memory, hands only that text to the LLM, and acknowledges the Worker only
after a delivery callback reports success. If delivery fails (or is not
configured), no `/ack` is sent and the Worker retains the bodies for the next
run (subject to its 24h TTL).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from .config import Settings
from .folding import plan_storm
from .headers import decode_from_name, decode_header_value
from .html_text import html_to_text, plain_text
from .llm import LLMClient, LLMError
from .models import (
    AckFailed,
    AckPayload,
    AckSucceeded,
    Briefing,
    EmailRow,
    LLMResult,
)
from .redaction import Redactor, budget_from_rules, mask_privacy_subject
from .rules_engine import Rules, RulesStore, classify
from .worker_api import WorkerAPI, WorkerAPIError

logger = logging.getLogger(__name__)


@dataclass
class DisplayItem:
    id: str
    source_account: str
    from_addr: str
    from_name: str
    subject: str
    status: str
    category: str | None
    summary: str | None
    action_needed: bool | None
    received_at: int
    has_attachments: bool
    attachment_names: list[str]
    is_truncated: bool
    folded_count: int = 1
    failure_reason: str | None = None
    retry_count: int = 0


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
    folded_groups: int = 0
    folded_emails: int = 0
    llm_representatives: int = 0
    delivered: bool = False
    acked: bool = False
    briefing_id: str | None = None
    delivery_error: str | None = None
    ack_error: str | None = None
    source_errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "summarized": self.summarized,
            "privacy": self.privacy,
            "noise": self.noise,
            "failed": self.failed,
            "folded_groups": self.folded_groups,
            "folded_emails": self.folded_emails,
            "llm_representatives": self.llm_representatives,
            "delivered": self.delivered,
            "acked": self.acked,
            "briefing_id": self.briefing_id,
            "delivery_error": self.delivery_error,
            "ack_error": self.ack_error,
            "source_errors": self.source_errors,
        }


@dataclass
class _Prepared:
    row: EmailRow
    from_name: str
    original_subject: str
    display_subject: str
    status: str
    category: str | None
    summary: str | None = None
    action_needed: bool | None = None
    failure_reason: str | None = None
    llm_subject: str = ""
    llm_body: str = ""
    folded_count: int = 1
    is_folded_member: bool = False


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
    """PRD §4.1 format. Phase 3 owns collision retry on /ack."""
    moment = now or datetime.now()
    return f"{moment.strftime('%Y%m%d_%H%M%S')}_{suffix or secrets.token_hex(2)}"


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        *,
        rules_store: RulesStore | None = None,
        worker: WorkerAPI | None = None,
        llm: LLMClient | None = None,
    ):
        self.settings = settings
        self.rules_store = rules_store or RulesStore(settings.rules_path)
        self._worker = worker or WorkerAPI(settings)
        self._llm = llm or LLMClient(settings)
        self._owns_worker = worker is None
        self._owns_llm = llm is None

    async def close(self) -> None:
        if self._owns_worker:
            await self._worker.close()
        if self._owns_llm:
            await self._llm.close()

    async def __aenter__(self) -> "Pipeline":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    def _prepare(self, row: EmailRow, rules: Rules) -> _Prepared:
        original_subject = decode_header_value(row.subject)
        from_name = decode_from_name(row.from_name, row.from_addr)
        if row.body_format == "html":
            body = html_to_text(row.body_text)
        else:
            body = plain_text(row.body_text)
        # Release the raw body reference as soon as the clean copy exists.
        row.body_text = None

        if row.status == "pending_privacy":
            return _Prepared(
                row=row,
                from_name=from_name,
                original_subject=original_subject,
                display_subject=mask_privacy_subject(original_subject),
                status="skipped_privacy",
                category="privacy",
            )

        label = classify(rules, row.from_addr, original_subject, body)
        if label == "noise":
            return _Prepared(
                row=row,
                from_name=from_name,
                original_subject=original_subject,
                display_subject="",
                status="skipped_noise",
                category="noise",
            )
        if label == "privacy":
            return _Prepared(
                row=row,
                from_name=from_name,
                original_subject=original_subject,
                display_subject=mask_privacy_subject(original_subject),
                status="skipped_privacy",
                category="privacy",
            )

        redactor = Redactor(rules)
        redacted_subject = redactor.redact(original_subject)
        redacted_body = budget_from_rules(redactor.redact(body), rules)
        return _Prepared(
            row=row,
            from_name=from_name,
            original_subject=original_subject,
            display_subject=redacted_subject,
            status="pending",
            category=None,
            llm_subject=redacted_subject,
            llm_body=redacted_body,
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
            members = [candidates[i].prepared_index for i in plan_members.get(candidate_index, [candidate_index])]
            size = group_sizes.get(candidate_index, 1)
            if isinstance(outcome, LLMResult):
                summary = outcome.one_line_summary
                if size > 1:
                    summary = f"{summary}{rules.annotation(size)}"
                for prepared_index in members:
                    item = prepared[prepared_index]
                    item.status = "summarized"
                    item.category = outcome.category
                    item.summary = summary
                    item.action_needed = outcome.action_needed
                    item.display_subject = item.llm_subject
                prepared[representative].folded_count = size
                for prepared_index in members:
                    if prepared_index != representative:
                        prepared[prepared_index].is_folded_member = True
                if size > 1:
                    stats.folded_groups += 1
                    stats.folded_emails += size - 1
            else:
                reason = outcome.reason if isinstance(outcome, LLMError) else "llm_unexpected_error"
                for prepared_index in members:
                    item = prepared[prepared_index]
                    item.status = "failed"
                    item.failure_reason = reason
                    item.category = None
                    item.summary = None
                    if prepared_index != representative:
                        item.is_folded_member = True

    def _build_ack(
        self,
        prepared: list[_Prepared],
        stats: RunStats,
        trigger_type: str,
        briefing_id: str,
        receipt: DeliveryReceipt,
    ) -> AckPayload:
        succeeded: list[AckSucceeded] = []
        failed: list[AckFailed] = []
        for item in prepared:
            row_id = item.row.id
            if item.status == "failed":
                failed.append(
                    AckFailed(id=row_id, reason=(item.failure_reason or "llm_failed")[:200])
                )
            elif item.status == "summarized":
                succeeded.append(
                    AckSucceeded(
                        id=row_id,
                        status="summarized",
                        category=item.category,  # type: ignore[arg-type]
                        ai_summary=item.summary,
                    )
                )
            elif item.status == "skipped_privacy":
                succeeded.append(
                    AckSucceeded(
                        id=row_id,
                        status="skipped_privacy",
                        category="privacy",
                        ai_summary=None,
                    )
                )
            elif item.status == "skipped_noise":
                succeeded.append(
                    AckSucceeded(
                        id=row_id,
                        status="skipped_noise",
                        category="noise",
                        ai_summary=None,
                    )
                )
        briefing = Briefing(
            id=briefing_id,
            trigger_type=trigger_type,  # type: ignore[arg-type]
            total_count=stats.total,
            summarized_count=stats.summarized,
            privacy_skipped_count=stats.privacy,
            noise_skipped_count=stats.noise,
            failed_count=stats.failed,
            content_text=receipt.content_text,
            push_channel=receipt.push_channel or "test",
            push_status="sent",
        )
        return AckPayload(briefing=briefing, succeeded=succeeded, failed=failed)

    def _draft(
        self,
        prepared: list[_Prepared],
        stats: RunStats,
        trigger_type: str,
        briefing_id: str,
    ) -> BriefingDraft:
        items: list[DisplayItem] = []
        for item in prepared:
            if item.status == "skipped_noise":
                continue
            if item.is_folded_member:
                # Folded group members reuse the representative summary and
                # are counted in its （同主题共 N 封） annotation, not shown
                # as separate entries.
                continue
            row = item.row
            items.append(
                DisplayItem(
                    id=row.id,
                    source_account=row.source_account,
                    from_addr=row.from_addr,
                    from_name=item.from_name,
                    subject=item.display_subject or item.original_subject,
                    status=item.status,
                    category=item.category,
                    summary=item.summary,
                    action_needed=item.action_needed,
                    received_at=row.received_at,
                    has_attachments=bool(row.has_attachments),
                    attachment_names=row.attachments,
                    is_truncated=bool(row.is_truncated),
                    folded_count=item.folded_count,
                    failure_reason=item.failure_reason,
                    retry_count=row.retry_count,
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
        )

    async def run(
        self,
        *,
        trigger_type: str = "cron",
        delivery: DeliveryFn | None = None,
        briefing_id: str | None = None,
        limit: int | None = None,
    ) -> RunStats:
        rules = self.rules_store.load()
        pending = await self._worker.fetch_pending(limit or self.settings.pending_limit)
        rows = pending.emails
        stats = RunStats(total=len(rows), briefing_id=briefing_id)
        if not rows:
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

        if delivery is None:
            return stats

        try:
            receipt = await delivery(draft)
        except Exception as exc:  # delivery must not leak a body into logs
            stats.delivery_error = f"delivery_exception:{type(exc).__name__}"
            return stats
        if not receipt.ok or receipt.push_status != "sent":
            stats.delivery_error = receipt.error or "delivery_not_ok"
            return stats

        stats.delivered = True
        ack_payload = self._build_ack(prepared, stats, trigger_type, briefing_id, receipt)
        attempts = max(0, self.settings.ack_id_retries) + 1
        for attempt in range(attempts):
            try:
                await self._worker.ack(ack_payload)
            except WorkerAPIError as exc:
                stats.ack_error = str(exc)
                # A duplicate briefing id makes D1's atomic batch fail before
                # any update is applied. Regenerate the id and retry. HTTP 500
                # is the Worker's only observable collision signal; a 409 is
                # accepted too for other ack implementations.
                if (
                    exc.status in (409, 500)
                    and attempt + 1 < attempts
                ):
                    candidate = make_briefing_id()
                    if candidate == briefing_id:
                        candidate = make_briefing_id()
                    briefing_id = candidate
                    stats.briefing_id = briefing_id
                    logger.warning(
                        "ack: retrying after HTTP %s with a new briefing id",
                        exc.status,
                    )
                    ack_payload = self._build_ack(
                        prepared, stats, trigger_type, briefing_id, receipt
                    )
                    continue
                return stats
            else:
                stats.acked = True
                return stats
        return stats
