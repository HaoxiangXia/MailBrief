from __future__ import annotations

import asyncio
import json
import logging

import pytest

from mailbrief.briefing import BriefingRenderer
from mailbrief.models import LLMResult
from mailbrief.pipeline import BriefingDraft, DeliveryReceipt
from mailbrief.pipeline_v2 import PipelineV2
from mailbrief.sources.base import EmailItem, SourceError, SourceFetchResult
from mailbrief.storage import BriefingRecord, EmailRecord, Storage, SyncCursor


class FakeLLM:
    def __init__(self, summary: str = "summary"):
        self.summary = summary
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    async def summarize(self, *, from_name, from_addr, subject, body):
        self.calls.append((from_addr, subject))
        return LLMResult(
            category="info",
            one_line_summary=self.summary,
            action_needed=False,
        )

    async def close(self):
        self.closed = True


class FakeSource:
    def __init__(
        self,
        account: str,
        *,
        items: tuple[EmailItem, ...] = (),
        next_cursor: str = "cursor-1",
        uidvalidity: str | None = "7",
        error: str | None = None,
    ):
        self.account = account
        self.protocol = "graph_delta" if account == "outlook" else "imap_uid"
        self.items = items
        self.next_cursor = next_cursor
        self.uidvalidity = uidvalidity
        self.error = error
        self.calls: list[tuple[str | None, str | None, int | None]] = []

    async def fetch(self, cursor, *, uidvalidity=None, last_sync_at=None):
        self.calls.append((cursor, uidvalidity, last_sync_at))
        if self.error:
            raise SourceError(self.account, self.error)
        return SourceFetchResult(
            account=self.account,
            items=self.items,
            next_cursor=self.next_cursor,
            uidvalidity=self.uidvalidity,
            last_sync_at=123,
        )


def _item(message_id: str, *, subject: str = "Subject") -> EmailItem:
    return EmailItem(
        account="outlook",
        message_id=message_id,
        from_addr="sender@example.com",
        from_name="Sender",
        to_addrs=("to@example.com",),
        subject=subject,
        received_at=1_700_000_000,
        body_text="body",
        body_format="text",
        has_attachments=False,
        attachment_names=(),
        size=42,
        source_uid=message_id,
    )


def _briefing(briefing_id: str = "b1") -> BriefingRecord:
    return BriefingRecord(
        id=briefing_id,
        trigger_type="manual",
        total_count=1,
        summarized_count=1,
        privacy_skipped_count=0,
        noise_skipped_count=0,
        failed_count=0,
        content_text="old brief",
        push_channel="telegram",
        push_status="sent",
        created_at=1,
    )


def _delivery(captured: list[BriefingDraft]):
    async def deliver(draft: BriefingDraft) -> DeliveryReceipt:
        captured.append(draft)
        return DeliveryReceipt(
            ok=True,
            content_text="rendered brief",
            push_channel="telegram",
            push_status="sent",
        )

    return deliver


def _run(settings, storage, sources, *, delivery=None, limit=None):
    async def scenario():
        async with PipelineV2(
            settings,
            storage,
            sources,
            llm=FakeLLM(),
        ) as pipeline:
            return await pipeline.run(
                trigger_type="manual", delivery=delivery, limit=limit
            )

    return asyncio.run(scenario())


def test_new_items_are_summarized_and_committed(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<one@example.com>"),))
    captured: list[BriefingDraft] = []
    stats = _run(settings, Storage(db), [source], delivery=_delivery(captured))

    assert stats.total == 1
    assert stats.summarized == 1
    assert stats.delivered and stats.acked
    assert len(captured) == 1
    with Storage(db) as storage:
        assert storage.latest_briefing().content_text == "rendered brief"  # type: ignore[union-attr]
        assert storage.existing_message_ids(["<one@example.com>"]) == {
            "<one@example.com>"
        }
        cursor = storage.get_cursor("outlook")
        assert cursor is not None
        assert cursor.cursor_value == "cursor-1"
        assert cursor.protocol == "graph_delta"


def test_pre_dedupe_skips_known_and_in_batch_duplicates(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    with Storage(db) as storage:
        storage.commit(
            _briefing(),
            [
                EmailRecord(
                    id="known",
                    message_id="<known@example.com>",
                    source_account="outlook",
                    from_addr="sender@example.com",
                    from_name=None,
                    subject="Known",
                    has_attachments=False,
                    attachment_names=(),
                    received_at=1,
                    status="summarized",
                )
            ],
            [],
        )
    source = FakeSource(
        "outlook",
        items=(
            _item("<known@example.com>"),
            _item("<new@example.com>"),
            _item("<new@example.com>"),
        ),
    )
    llm = FakeLLM()
    captured: list[BriefingDraft] = []

    async def scenario():
        async with PipelineV2(
            settings, Storage(db), [source], llm=llm
        ) as pipeline:
            return await pipeline.run(
                trigger_type="manual", delivery=_delivery(captured)
            )

    stats = asyncio.run(scenario())
    assert stats.total == 1
    assert len(llm.calls) == 1
    with Storage(db) as storage:
        assert storage.existing_message_ids(
            ["<new@example.com>", "<known@example.com>"]
        ) == {"<new@example.com>", "<known@example.com>"}


def test_source_failure_is_isolated_and_successful_cursor_advances(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    good = FakeSource(
        "outlook",
        items=(_item("<good@example.com>"),),
        next_cursor="good-cursor",
    )
    bad = FakeSource("gmail", error="auth_expired", next_cursor="bad-cursor")
    captured: list[BriefingDraft] = []
    stats = _run(
        settings,
        Storage(db),
        [good, bad],
        delivery=_delivery(captured),
    )
    assert stats.total == 1
    assert stats.source_errors == ["gmail: auth_expired"]
    assert captured[0].source_errors == ["gmail: auth_expired"]
    with Storage(db) as storage:
        assert storage.get_cursor("outlook").cursor_value == "good-cursor"  # type: ignore[union-attr]
        assert storage.get_cursor("gmail") is None


def test_first_run_with_no_items_commits_cursor_without_push(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("qq", items=(), next_cursor="latest-uid")
    captured: list[BriefingDraft] = []
    stats = _run(
        settings, Storage(db), [source], delivery=_delivery(captured)
    )
    assert stats.total == 0
    assert stats.delivered is False
    assert captured == []
    with Storage(db) as storage:
        cursor = storage.get_cursor("qq")
        assert cursor is not None and cursor.cursor_value == "latest-uid"
        assert storage.latest_briefing() is None


def test_limit_does_not_advance_cursor_and_is_not_lost(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource(
        "outlook",
        items=(_item("<one@example.com>"), _item("<two@example.com>")),
    )
    captured: list[BriefingDraft] = []
    stats = _run(
        settings, Storage(db), [source], delivery=_delivery(captured), limit=1
    )
    assert stats.total == 1
    with Storage(db) as storage:
        assert storage.get_cursor("outlook") is None
        assert storage.existing_message_ids(
            ["<one@example.com>", "<two@example.com>"]
        ) == {"<one@example.com>"}


def test_delivery_failure_does_not_commit(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<one@example.com>"),))

    async def failed_delivery(draft):
        return DeliveryReceipt(ok=False, error="telegram_down")

    stats = _run(
        settings, Storage(db), [source], delivery=failed_delivery
    )
    assert stats.delivered is False
    with Storage(db) as storage:
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None
        assert storage.existing_message_ids(["<one@example.com>"]) == set()


def test_source_error_banner_is_rendered() -> None:
    draft = BriefingDraft(
        id="b",
        trigger_type="manual",
        total_count=0,
        summarized_count=0,
        privacy_skipped_count=0,
        noise_skipped_count=0,
        failed_count=0,
        source_errors=["outlook: auth_expired", "qq: timeout"],
    )
    rendered = BriefingRenderer().render_html(draft)
    assert "⚠️ 同步源异常" in rendered
    assert "outlook: auth_expired" in rendered
    assert "qq: timeout" in rendered
    chunks = BriefingRenderer().render_chunks(draft)
    assert "⚠️ 同步源异常" in chunks[0]


def test_dry_run_no_items_does_not_commit_cursor(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("qq", items=(), next_cursor="latest-uid")
    stats = _run(settings, Storage(db), [source], delivery=None)
    assert stats.total == 0
    with Storage(db) as storage:
        assert storage.get_cursor("qq") is None


def test_non_reply_storm_uses_one_llm_call(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource(
        "outlook",
        items=tuple(
            _item(f"<storm-{index}@example.com>", subject="Alert")
            for index in range(5)
        ),
    )
    llm = FakeLLM()

    async def scenario():
        async with PipelineV2(
            settings, Storage(db), [source], llm=llm
        ) as pipeline:
            return await pipeline.run(
                trigger_type="manual",
                delivery=_delivery([]),
            )

    stats = asyncio.run(scenario())
    assert stats.total == 5
    assert stats.summarized == 5
    assert stats.folded_groups == 1
    assert stats.folded_emails == 4
    assert len(llm.calls) == 1


class FailingLLM(FakeLLM):
    async def summarize(self, **kwargs):
        from mailbrief.llm import LLMError

        raise LLMError("llm_schema_error")


def test_failed_llm_item_is_rendered_as_dead_letter(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<bad@example.com>"),))
    captured: list[BriefingDraft] = []

    async def scenario():
        async with PipelineV2(
            settings,
            Storage(db),
            [source],
            llm=FailingLLM(),
        ) as pipeline:
            return await pipeline.run(
                trigger_type="manual", delivery=_delivery(captured)
            )

    stats = asyncio.run(scenario())
    assert stats.failed == 1
    assert stats.summarized == 0
    assert captured[0].failed_count == 1
    rendered = BriefingRenderer().render_html(captured[0])
    assert "⚠️ 异常未解析提醒" in rendered
    assert "失败 1" in rendered


def test_source_failure_logs_warning(settings, tmp_path, caplog) -> None:
    db = tmp_path / "mailbrief.db"
    bad = FakeSource("outlook", error="auth_expired")
    with caplog.at_level(logging.WARNING, logger="mailbrief.pipeline_v2"):
        stats = _run(settings, Storage(db), [bad], delivery=None)
    assert stats.source_errors == ["outlook: auth_expired"]
    assert any(
        record.levelno == logging.WARNING
        and "source outlook failed: auth_expired" in record.message
        for record in caplog.records
    )
