"""End-to-end: 20 fixture mails -> template -> mock Telegram -> local commit."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

import httpx

from mailbrief.briefing import BriefingRenderer, TRUNCATED_MARKER
from mailbrief.llm import LLMClient
from mailbrief.pipeline import DeliveryReceipt, Pipeline
from mailbrief.sources.base import EmailItem, SourceFetchResult
from mailbrief.storage import Storage
from mailbrief.telegram import TelegramClient

from tests.helpers import (
    FIXTURES_DIR,
    load_fixture_items,
    load_fixture_rows,
    runtime_secret_values,
    scan_files_for_secrets,
)
from tests.support.mock_servers import MockLLM, MockTelegramAPI

VPS_ROOT = FIXTURES_DIR.parents[1]


class FakeSource:
    def __init__(self, account: str, items: list[EmailItem]):
        self.account = account
        self.protocol = "graph_delta" if account == "outlook" else "imap_uid"
        self.items = items
        self.max_items_calls: list[int | None] = []
        self.known_message_id_calls: list[object] = []

    async def fetch(
        self,
        cursor,
        *,
        uidvalidity=None,
        last_sync_at=None,
        max_items=None,
        known_message_id=None,
    ):
        self.max_items_calls.append(max_items)
        self.known_message_id_calls.append(known_message_id)
        return SourceFetchResult(
            account=self.account,
            items=tuple(self.items),
            next_cursor=f"cursor-{self.account}",
            uidvalidity="9" if self.protocol == "imap_uid" else None,
            last_sync_at=123,
        )


def _sources() -> list[FakeSource]:
    grouped: dict[str, list[EmailItem]] = defaultdict(list)
    for item in load_fixture_items():
        grouped[item.account].append(item)
    return [FakeSource(account, items) for account, items in sorted(grouped.items())]


async def _run(
    settings,
    db: Path,
    sources,
    telegram: MockTelegramAPI,
    *,
    observer=None,
    briefing_id=None,
):
    renderer = BriefingRenderer()
    async with httpx.AsyncClient(timeout=20) as http:
        pipeline = Pipeline(
            settings,
            Storage(db),
            sources,
            llm=LLMClient(settings, client=http),
        )
        telegram_client = TelegramClient(settings, client=http)

        async def delivery(draft):
            chunks = renderer.render_chunks(draft)
            if observer is not None:
                observer(draft, chunks)
            await telegram_client.send_chunks(chunks)
            return DeliveryReceipt(
                ok=True,
                content_text=renderer.render_html(draft),
                push_channel="telegram",
                push_status="sent",
            )

        return await pipeline.run(
            trigger_type="manual",
            delivery=delivery,
            briefing_id=briefing_id,
        )


def test_twenty_mail_fixture_template_telegram_commit_no_leak(
    settings, tmp_path, caplog
) -> None:
    rows = load_fixture_rows()
    llm = MockLLM(delay=0.01)
    telegram = MockTelegramAPI()
    db = tmp_path / "mailbrief.db"
    tuned = replace(
        settings,
        llm_base_url=f"{llm.base_url}/v1",
        llm_backoff_base=0.001,
        telegram_bot_token="test-bot-token",
        telegram_chat_id="42",
        telegram_api_base=telegram.base_url,
    )
    captured: dict = {}
    start = time.time()

    def observer(draft, chunks):
        with Storage(db) as storage:
            assert storage.latest_briefing() is None
        captured["draft"] = draft
        captured["chunks"] = chunks

    try:
        with caplog.at_level(logging.DEBUG):
            sources = _sources()
            stats = asyncio.run(
                _run(tuned, db, sources, telegram, observer=observer)
            )
        draft = captured["draft"]
        assert all(
            source.max_items_calls == [tuned.max_emails_per_run]
            for source in sources
        )
        assert all(
            callable(source.known_message_id_calls[0]) for source in sources
        )
        assert stats.total == 20
        assert stats.summarized == 16
        assert stats.privacy == 2
        assert stats.noise == 1
        assert stats.failed == 1
        assert stats.delivered is True
        assert stats.committed is True

        assert telegram.statuses and all(status == 200 for status in telegram.statuses)
        assert all(
            len(text) <= 3500
            and sum(2 if ord(c) > 0xFFFF else 1 for c in text) <= 3500
            for text in telegram.texts
        )
        joined = "\n".join(telegram.texts)
        assert "📎 附件: schedule.pdf, photo.jpg" in joined
        assert TRUNCATED_MARKER in joined
        assert "🔒 隐私保护已跳过" in joined
        assert "您的信用卡账单" in joined
        assert "Your verification code is [CODE]" in joined
        assert "⏳ 待总结邮件（下次定时重试）" in joined
        assert "🧭 本轮概览" in joined
        assert "本轮汇总 12 封邮件" in joined
        assert "✅ 待办清单" in joined
        assert "Reply to the sender about:" in joined
        assert "Mock summary:" in joined

        # No fixture secret anywhere in the pushed text or logs.
        secrets = runtime_secret_values(rows)
        for secret in secrets:
            assert secret not in joined
            assert secret not in caplog.text
        assert "QUOTED_SECRET_OLD_CONTENT" not in joined

        # The same content is stored locally and no body column exists.
        with Storage(db) as storage:
            latest = storage.latest_briefing()
            assert latest is not None
            assert latest.id == stats.briefing_id
            assert latest.content_text == BriefingRenderer().render_html(draft)
            assert latest.push_channel == "telegram"
            columns = {
                row[1]
                for row in storage.connection.execute("PRAGMA table_info(emails)")
            }
            assert "body_text" not in columns
            assert (
                storage.connection.execute("SELECT COUNT(*) FROM emails").fetchone()[
                    0
                ]
                == 20
            )
            for secret in secrets:
                dump = "\n".join(
                    str(value)
                    for row in storage.connection.execute("SELECT * FROM emails")
                    for value in tuple(row)
                )
                assert secret not in dump

        # No bodies on source/config files and no recent temp file with secrets.
        hits = scan_files_for_secrets(
            [
                VPS_ROOT / "src",
                VPS_ROOT / "rules.yaml",
                VPS_ROOT / "pyproject.toml",
                VPS_ROOT / "README.md",
            ],
            secrets,
        )
        assert hits == []
        hits = scan_files_for_secrets(
            [Path(tempfile.gettempdir())],
            secrets,
            exclude_dirs={"fixtures"},
            modified_after=start - 1,
            max_bytes=1024 * 1024,
        )
        assert hits == []
    finally:
        llm.close()
        telegram.close()


def test_repeated_explicit_briefing_id_leaves_original_commit_intact(settings, tmp_path) -> None:
    item = next(
        row
        for row in load_fixture_items()
        if row.message_id == "<fixture-06@company.example>"
    )
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    db = tmp_path / "mailbrief.db"
    tuned = replace(
        settings,
        llm_base_url=f"{llm.base_url}/v1",
        llm_backoff_base=0.001,
        telegram_bot_token="test-bot-token",
        telegram_chat_id="42",
        telegram_api_base=telegram.base_url,
    )
    source = FakeSource("outlook", [item])
    fixed = "20261129_120000_abcd"
    try:
        first = asyncio.run(_run(tuned, db, [source], telegram, briefing_id=fixed))
        assert first.committed is True
        assert first.briefing_id == fixed

        second_item = replace_item(item, "<fixture-06b@company.example>", subject="Re: 后续")
        source.items.append(second_item)
        second = asyncio.run(_run(tuned, db, [source], telegram, briefing_id=fixed))
        assert second.delivered is True
        assert second.committed is False
        assert second.commit_error == "storage_commit:IntegrityError"

        with Storage(db) as storage:
            count = storage.connection.execute(
                "SELECT COUNT(*) FROM briefings WHERE id = ?", (fixed,)
            ).fetchone()[0]
            assert count == 1
            assert storage.existing_message_ids(
                ["<fixture-06@company.example>", "<fixture-06b@company.example>"]
            ) == {"<fixture-06@company.example>"}
    finally:
        llm.close()
        telegram.close()


def replace_item(item: EmailItem, message_id: str, *, subject: str) -> EmailItem:
    return EmailItem(
        account=item.account,
        message_id=message_id,
        from_addr=item.from_addr,
        from_name=item.from_name,
        to_addrs=item.to_addrs,
        subject=subject,
        received_at=item.received_at + 1,
        body_text=item.body_text,
        body_format=item.body_format,
        has_attachments=item.has_attachments,
        attachment_names=item.attachment_names,
        size=item.size,
        source_uid=message_id,
        is_truncated=item.is_truncated,
    )
