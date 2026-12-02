from __future__ import annotations

import asyncio
import functools
from dataclasses import replace

import pytest

from mailbrief import cli, push
from mailbrief.bot import Bot
from mailbrief.config import ConfigError, ImapAccountConfig
from mailbrief.lock import ProcessLock
from mailbrief.models import BatchOverview, LLMResult
from mailbrief.pipeline import Pipeline, RunStats
from mailbrief.sources.base import EmailItem, SourceError, SourceFetchResult
from mailbrief.sources.imap_client import ImapSource
from mailbrief.storage import BriefingRecord, Storage
from mailbrief.telegram import TelegramError


class FakeLLM:
    async def summarize(self, **kwargs):
        return LLMResult(
            category="info", action_needed=False, summary_points=["summary"]
        )

    async def synthesize_batch(self, items):
        return BatchOverview(
            overview=f"本轮汇总 {len(items)} 封邮件。",
            action_items=[],
        )

    async def close(self):
        return None


class FakeSource:
    account = "outlook"
    protocol = "graph_delta"

    def __init__(
        self,
        *,
        items: tuple[EmailItem, ...] | None = None,
        next_cursor: str = "cursor-1",
        error: str | None = None,
    ):
        self.error = error
        self.items = items if items is not None else (_item(),)
        self.next_cursor = next_cursor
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
        if self.error:
            raise SourceError(self.account, self.error)
        return SourceFetchResult(
            account=self.account,
            items=self.items,
            next_cursor=self.next_cursor,
            last_sync_at=123,
        )


def _item() -> EmailItem:
    return EmailItem(
        account="outlook",
        message_id="<one@example.com>",
        from_addr="sender@example.com",
        from_name="Sender",
        to_addrs=("to@example.com",),
        subject="Subject",
        received_at=1_700_000_000,
        body_text="body",
    )


class FakeTelegram:
    def __init__(self):
        self.chunks: list[list[str]] = []
        self.plain: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def send_chunks(self, chunks, chat_id=None):
        self.chunks.append(list(chunks))

    async def send_plain(self, text, chat_id=None):
        self.plain.append(text)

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


def test_build_sources_empty_is_a_config_error(settings) -> None:
    configured = replace(settings, outlook_client_id="", imap_accounts=())
    with pytest.raises(ConfigError) as raised:
        push.build_sources(configured)
    assert "email source" in str(raised.value)


def test_run_once_commits_without_worker(monkeypatch, settings, tmp_path) -> None:
    settings = _settings(settings, tmp_path)
    source = FakeSource()
    telegram = FakeTelegram()
    monkeypatch.setattr(push, "build_sources", lambda _settings: [source])
    monkeypatch.setattr(push, "TelegramClient", lambda _settings: telegram)
    monkeypatch.setattr(push, "Pipeline", functools.partial(Pipeline, llm=FakeLLM()))
    result = asyncio.run(push.run_once(settings))
    assert result.status == "ok"
    assert result.stats is not None and result.stats.committed
    assert source.max_items_calls == [settings.max_emails_per_run]
    assert callable(source.known_message_id_calls[0])
    assert telegram.chunks
    with Storage(settings.db_path) as storage:
        assert storage.latest_briefing() is not None
        assert storage.get_cursor("outlook").cursor_value == "cursor-1"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("status", "error", "exit_code"),
    [
        ("ok", None, 0),
        ("delivery_failed", "telegram_unavailable", 4),
        ("commit_failed", "storage_commit:IntegrityError", 5),
    ],
)
def test_run_once_with_no_new_mail(
    monkeypatch, settings, tmp_path, status, error, exit_code
) -> None:
    settings = _settings(settings, tmp_path)
    source = FakeSource(items=())
    telegram = FakeTelegram()
    monkeypatch.setattr(push, "build_sources", lambda _settings: [source])
    monkeypatch.setattr(push, "TelegramClient", lambda _settings: telegram)
    monkeypatch.setattr(push, "Pipeline", functools.partial(Pipeline, llm=FakeLLM()))

    if status == "delivery_failed":
        async def fail_delivery(chunks):
            assert "本轮没有新邮件。" in chunks[0]
            raise TelegramError("telegram_unavailable")

        monkeypatch.setattr(telegram, "send_chunks", fail_delivery)
    if status == "commit_failed":
        with Storage(settings.db_path) as storage:
            storage.connection.execute(
                """
                CREATE TRIGGER reject_cursor BEFORE INSERT ON sync_cursors
                BEGIN
                    SELECT RAISE(ABORT, 'test cursor write failure');
                END
                """
            )

    result = asyncio.run(push.run_once(settings))

    assert result.status == status
    assert result.error == error
    assert cli._exit_code(result) == exit_code
    assert result.stats is not None and result.stats.total == 0
    assert result.stats.delivered == (status != "delivery_failed")
    assert result.stats.committed == (status == "ok")
    if result.stats.delivered:
        assert len(telegram.chunks) == 1
        assert "本轮没有新邮件。" in telegram.chunks[0][0]
    with Storage(settings.db_path) as storage:
        briefing = storage.latest_briefing()
        cursor = storage.get_cursor("outlook")
        if status == "ok":
            assert briefing is not None and briefing.total_count == 0
            assert "本轮没有新邮件。" in briefing.content_text
            assert cursor is not None and cursor.cursor_value == "cursor-1"
        else:
            assert briefing is None
            assert cursor is None


def test_run_once_delivers_source_error_alert_then_suppresses(
    monkeypatch, settings, tmp_path
) -> None:
    settings = _settings(settings, tmp_path)
    source = FakeSource(items=(), error="auth_expired")
    telegram = FakeTelegram()
    monkeypatch.setattr(push, "build_sources", lambda _settings: [source])
    monkeypatch.setattr(push, "TelegramClient", lambda _settings: telegram)
    monkeypatch.setattr(push, "Pipeline", functools.partial(Pipeline, llm=FakeLLM()))

    first = asyncio.run(push.run_once(settings))
    assert first.status == "ok"
    assert first.stats is not None
    assert first.stats.total == 0
    assert first.stats.source_errors == ["outlook: auth_expired"]
    assert first.stats.committed is True
    assert telegram.chunks and "同步源异常" in telegram.chunks[0][0]

    second = asyncio.run(push.run_once(settings))
    assert second.status == "ok"
    assert second.stats is not None
    assert second.stats.alert_suppressed is True
    assert len(telegram.chunks) == 1


def test_bot_mail_sends_one_empty_briefing(monkeypatch, settings, tmp_path) -> None:
    settings = _settings(settings, tmp_path)
    source = FakeSource(items=())
    telegram = FakeTelegram()
    monkeypatch.setattr(push, "build_sources", lambda _settings: [source])
    monkeypatch.setattr(push, "TelegramClient", lambda _settings: telegram)
    monkeypatch.setattr(push, "Pipeline", functools.partial(Pipeline, llm=FakeLLM()))
    bot = Bot(settings, telegram=telegram)

    asyncio.run(bot._handle_mail(123))

    assert len(telegram.chunks) == 1
    assert "本轮没有新邮件。" in telegram.chunks[0][0]
    assert telegram.plain == []
    with Storage(settings.db_path) as storage:
        briefing = storage.latest_briefing()
        assert briefing is not None and briefing.trigger_type == "manual"


def test_bot_mail_reports_source_error_instead_of_empty(monkeypatch, settings) -> None:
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
    assert telegram.plain
    assert "同步源异常" in telegram.plain[0]
    assert "暂无待处理邮件" not in telegram.plain[0]


def test_bot_mail_survives_config_and_unexpected_errors(
    monkeypatch, settings
) -> None:
    settings = replace(
        settings, telegram_bot_token="bot-token", telegram_chat_id="123"
    )
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)

    async def config_failure(*args, **kwargs):
        raise ConfigError("no email source configured")

    monkeypatch.setattr(push, "run_once", config_failure)
    asyncio.run(bot._handle_mail(123))
    assert "配置错误" in telegram.plain[-1]

    async def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(push, "run_once", crash)
    asyncio.run(bot._handle_mail(123))
    assert "运行失败：RuntimeError" in telegram.plain[-1]

    async def locked(*args, **kwargs):
        return push.JobResult(status="locked")

    monkeypatch.setattr(push, "run_once", locked)
    asyncio.run(bot._handle_mail(123))
    assert "已有任务正在运行" in telegram.plain[-1]


def test_handle_update_command_exception_does_not_escape(
    monkeypatch, settings
) -> None:
    settings = replace(
        settings, telegram_bot_token="bot-token", telegram_chat_id="123"
    )
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)

    async def explode(chat_id):
        raise RuntimeError("handler bug")

    monkeypatch.setattr(bot, "_handle_last", explode)
    update = {
        "update_id": 1,
        "message": {"chat": {"id": 123}, "text": "/last"},
    }
    assert asyncio.run(bot.handle_update(update)) is True
    assert "命令执行失败" in telegram.plain[-1]


def test_bot_last_reads_local_briefing_via_html_chunks(settings, tmp_path) -> None:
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
                content_text="<b>local brief</b>",
                push_channel="telegram",
                push_status="sent",
            )
        )
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)
    asyncio.run(bot._handle_last(123))
    assert telegram.chunks == [["<b>local brief</b>"]]


def test_bot_last_without_db_and_with_corrupt_db_survive(
    settings, tmp_path
) -> None:
    settings = replace(
        settings,
        telegram_bot_token="bot-token",
        telegram_chat_id="123",
        db_path=tmp_path / "missing" / "mailbrief.db",
    )
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)
    asyncio.run(bot._handle_last(123))
    assert telegram.plain[-1] == "📭 暂无历史简报"

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not a sqlite database")
    settings = replace(settings, db_path=corrupt)
    telegram = FakeTelegram()
    bot = Bot(settings, telegram=telegram)
    asyncio.run(bot._handle_last(123))
    assert telegram.plain[-1] == "⚠️ 读取简报失败"


def test_cli_dry_run_uses_sources_without_commit(monkeypatch, settings, tmp_path) -> None:
    settings = replace(settings, db_path=tmp_path / "mailbrief.db", lock_path=tmp_path / "job.lock")
    source = FakeSource()

    def build_sources(configured):
        assert not ProcessLock(configured.lock_path).acquire()
        return [source]

    monkeypatch.setattr(cli, "build_sources", build_sources)
    monkeypatch.setattr(cli, "Pipeline", functools.partial(Pipeline, llm=FakeLLM()))
    with ProcessLock(settings.lock_path):
        assert asyncio.run(
            cli._run_dry(settings, trigger="manual", limit=None, briefing_id=None)
        ) == cli.EXIT_LOCKED
        assert not settings.db_path.exists()
    code = asyncio.run(
        cli._run_dry(settings, trigger="manual", limit=None, briefing_id=None)
    )
    assert code == 0
    with ProcessLock(settings.lock_path):
        assert source.max_items_calls
    with Storage(settings.db_path) as storage:
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None


@pytest.mark.parametrize("command", ["--once", "run"])
@pytest.mark.parametrize("limit", ["0", "-1"])
def test_cli_rejects_nonpositive_limits(command, limit) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main([command, "--limit", limit])
    assert raised.value.code == cli.EXIT_CONFIG


def test_cli_exit_codes_map_commit_failed() -> None:
    assert cli._exit_code(push.JobResult(status="ok")) == cli.EXIT_OK
    assert cli._exit_code(push.JobResult(status="locked")) == cli.EXIT_LOCKED
    assert (
        cli._exit_code(push.JobResult(status="delivery_failed"))
        == cli.EXIT_DELIVERY
    )
    assert (
        cli._exit_code(push.JobResult(status="commit_failed")) == cli.EXIT_COMMIT
    )
