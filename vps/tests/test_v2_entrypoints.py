from __future__ import annotations

import asyncio
import functools
from dataclasses import replace

import pytest

from mailbrief import cli, push
from mailbrief.bot import Bot
from mailbrief.config import ImapAccountConfig
from mailbrief.models import LLMResult
from mailbrief.pipeline import RunStats
from mailbrief.pipeline_v2 import PipelineV2
from mailbrief.sources.base import EmailItem, SourceError, SourceFetchResult
from mailbrief.sources.imap_client import ImapSource
from mailbrief.storage import BriefingRecord, Storage


class FakeLLM:
    async def summarize(self, **kwargs):
        return LLMResult(
            category="info", one_line_summary="summary", action_needed=False
        )

    async def close(self):
        return None


class FakeSource:
    account = "outlook"
    protocol = "graph_delta"

    def __init__(self, *, error: str | None = None):
        self.error = error

    async def fetch(self, cursor, *, uidvalidity=None, last_sync_at=None):
        if self.error:
            raise SourceError(self.account, self.error)
        return SourceFetchResult(
            account=self.account,
            items=(
                EmailItem(
                    account="outlook",
                    message_id="<one@example.com>",
                    from_addr="sender@example.com",
                    from_name="Sender",
                    to_addrs=("to@example.com",),
                    subject="Subject",
                    received_at=1_700_000_000,
                    body_text="body",
                ),
            ),
            next_cursor="cursor-1",
            last_sync_at=123,
        )


class FakeTelegram:
    def __init__(self):
        self.chunks = []
        self.texts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def send_chunks(self, chunks):
        self.chunks = list(chunks)

    async def send_plain(self, text, chat_id=None):
        self.texts.append((chat_id, text))

    async def close(self):
        return None


def _settings(settings, tmp_path):
    return replace(
        settings,
        telegram_bot_token="bot-token",
        telegram_chat_id="123",
        db_path=tmp_path / "mailbrief.db",
        lock_path=tmp_path / "mailbrief.lock",
    )


def test_build_sources_from_imap_accounts(settings) -> None:
    configured = replace(
        settings,
        outlook_client_id="",
        imap_accounts=(
            ImapAccountConfig(
                account="gmail",
                host="imap.gmail.com",
                port=993,
                username="user",
                password="secret",
            ),
        ),
    )
    sources = push.build_sources(configured)
    assert len(sources) == 1
    assert isinstance(sources[0], ImapSource)
    assert sources[0].account == "gmail"


def test_run_once_selects_v2_and_commits(monkeypatch, settings, tmp_path) -> None:
    settings = _settings(settings, tmp_path)
    source = FakeSource()
    telegram = FakeTelegram()
    monkeypatch.setattr(push, "build_sources", lambda _settings: [source])
    monkeypatch.setattr(push, "TelegramClient", lambda _settings: telegram)
    monkeypatch.setattr(
        push,
        "PipelineV2",
        functools.partial(PipelineV2, llm=FakeLLM()),
    )
    result = asyncio.run(push.run_once(settings))
    assert result.status == "ok"
    assert result.stats is not None and result.stats.acked
    assert telegram.chunks
    with Storage(settings.db_path) as storage:
        assert storage.latest_briefing() is not None


def test_run_once_delivers_source_error_alert_with_zero_items(
    monkeypatch, settings, tmp_path
) -> None:
    settings = _settings(settings, tmp_path)
    source = FakeSource(error="auth_expired")
    telegram = FakeTelegram()
    monkeypatch.setattr(push, "build_sources", lambda _settings: [source])
    monkeypatch.setattr(push, "TelegramClient", lambda _settings: telegram)
    monkeypatch.setattr(
        push,
        "PipelineV2",
        functools.partial(PipelineV2, llm=FakeLLM()),
    )
    result = asyncio.run(push.run_once(settings))
    assert result.status == "ok"
    assert result.stats is not None
    assert result.stats.total == 0
    assert result.stats.source_errors == ["outlook: auth_expired"]
    assert result.stats.acked is True
    assert telegram.chunks and "同步源异常" in telegram.chunks[0]


def test_bot_mail_reports_source_error_instead_of_empty(
    monkeypatch, settings
) -> None:
    settings = replace(
        settings,
        telegram_bot_token="bot-token",
        telegram_chat_id="123",
    )
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)

    async def fake_run_once(*args, **kwargs):
        return push.JobResult(
            status="ok",
            stats=RunStats(total=0, source_errors=["qq: timeout"]),
        )

    monkeypatch.setattr(push, "run_once", fake_run_once)
    asyncio.run(bot._handle_mail(123))
    assert telegram.texts
    assert "同步源异常" in telegram.texts[0][1]
    assert "暂无待处理邮件" not in telegram.texts[0][1]


def test_bot_last_reads_local_briefing(settings, tmp_path) -> None:
    settings = replace(
        settings,
        telegram_bot_token="bot-token",
        telegram_chat_id="123",
        db_path=tmp_path / "mailbrief.db",
    )
    with Storage(settings.db_path) as storage:
        storage.commit(
            BriefingRecord(
                id="b",
                trigger_type="manual",
                total_count=0,
                summarized_count=0,
                privacy_skipped_count=0,
                noise_skipped_count=0,
                failed_count=0,
                content_text="local brief",
                push_channel="telegram",
                push_status="sent",
            )
        )
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)
    asyncio.run(bot._handle_last(123))
    assert telegram.texts == [(123, "local brief")]


def test_cli_dry_run_uses_v2_sources(monkeypatch, settings, tmp_path) -> None:
    settings = replace(settings, db_path=tmp_path / "mailbrief.db")
    monkeypatch.setattr(cli, "build_sources", lambda _settings: [FakeSource()])
    monkeypatch.setattr(
        cli,
        "PipelineV2",
        functools.partial(PipelineV2, llm=FakeLLM()),
    )
    code = asyncio.run(
        cli._run_dry(
            settings, trigger="manual", limit=None, briefing_id=None
        )
    )
    assert code == 0
