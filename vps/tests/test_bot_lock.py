"""Bot handlers, HTTP trigger, flock and memory measurements on v2 sources."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

import mailbrief.bot as bot_module
from mailbrief import push
from mailbrief.bot import Bot, HttpTrigger
from mailbrief.briefing import CHUNK_LIMIT, _fits
from mailbrief.config import Settings
from mailbrief.sources.base import EmailItem, SourceError, SourceFetchResult
from mailbrief.storage import BriefingRecord, Storage
from mailbrief.telegram import TelegramClient

from tests.helpers import FIXTURES_DIR
from tests.support.mock_servers import MockLLM, MockTelegramAPI

VPS_ROOT = FIXTURES_DIR.parents[1]
BOT_TOKEN = "test-bot-token"


class FakeSource:
    def __init__(
        self,
        account: str = "gmail",
        *,
        items: list[EmailItem] | None = None,
        next_cursor: str = "cursor-1",
        error: str | None = None,
    ):
        self.account = account
        self.protocol = "imap_uid" if account != "outlook" else "graph_delta"
        self.items = list(items or [])
        self.next_cursor = next_cursor
        self.error = error
        self.max_items_calls: list[int | None] = []

    def add(self, item: EmailItem) -> None:
        self.items.append(item)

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
        if self.error:
            raise SourceError(self.account, self.error)
        return SourceFetchResult(
            account=self.account,
            items=tuple(self.items),
            next_cursor=self.next_cursor,
            uidvalidity="9" if self.protocol == "imap_uid" else None,
            last_sync_at=123,
        )


def _item(
    message_id: str,
    subject: str,
    received: int,
    *,
    account: str = "gmail",
    body: str | None = None,
) -> EmailItem:
    return EmailItem(
        account=account,
        message_id=message_id,
        from_addr="bot@example.com",
        from_name="Bot Sender",
        to_addrs=("gmail@mailbrief.example",),
        subject=subject,
        received_at=received,
        body_text=body or f"body for {message_id}",
        body_format="text",
    )


def _settings(
    settings: Settings,
    llm: MockLLM,
    telegram: MockTelegramAPI,
    lock_path: Path,
    **overrides,
) -> Settings:
    values = dict(
        llm_base_url=f"{llm.base_url}/v1",
        llm_api_key="test-llm-key",
        llm_model="mock-model",
        llm_backoff_base=0.001,
        llm_max_attempts=3,
        telegram_bot_token=BOT_TOKEN,
        telegram_chat_id="42",
        telegram_api_base=telegram.base_url,
        lock_path=lock_path,
        db_path=lock_path.parent / "mailbrief.db",
    )
    values.update(overrides)
    return replace(settings, **values)


def _update(update_id: int, text: str, chat_id: int | str = 42) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": chat_id},
            "text": text,
        },
    }


def test_mail_and_last_handlers(tmp_path: Path, settings) -> None:
    source = FakeSource(items=[_item("<bot-a@example>", "Bot mail", 1_764_376_300)])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    configured = _settings(settings, llm, telegram, tmp_path / "lock")

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as http:
            bot = Bot(
                configured, telegram=TelegramClient(configured, client=http)
            )
            await bot.handle_update(_update(1, "/mail"))
            await bot.handle_update(_update(2, "/last"))
            await bot.handle_update(_update(3, "/mail", chat_id=999))

    try:
        monkeypatch_source = [source]
        original = push.build_sources
        push.build_sources = lambda _settings: monkeypatch_source
        try:
            asyncio.run(scenario())
        finally:
            push.build_sources = original
        texts = telegram.texts
        assert any("✅ 简报已推送" in text for text in texts)
        assert any("MailBrief" in text for text in texts)
        assert any("<b>" in text for text in texts)
        with Storage(configured.db_path) as storage:
            assert storage.latest_briefing() is not None
    finally:
        llm.close()
        telegram.close()


def test_unauthorized_chat_ignored_and_last_without_briefing(
    tmp_path: Path, settings
) -> None:
    source = FakeSource(items=[])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    configured = _settings(settings, llm, telegram, tmp_path / "lock")

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as http:
            bot = Bot(
                configured, telegram=TelegramClient(configured, client=http)
            )
            assert await bot.handle_update(_update(1, "/mail", chat_id=999)) is False
            assert await bot.handle_update(_update(2, "/last", chat_id=42)) is True

    try:
        original = push.build_sources
        push.build_sources = lambda _settings: [source]
        try:
            asyncio.run(scenario())
        finally:
            push.build_sources = original
        assert telegram.texts[-1] == "📭 暂无历史简报"
    finally:
        llm.close()
        telegram.close()


def test_two_mail_same_minute_distinct_ids_no_pk_conflict(
    tmp_path: Path, settings
) -> None:
    source = FakeSource(items=[_item("<same-1@example>", "Same minute one", 1_764_376_400)])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    configured = _settings(settings, llm, telegram, tmp_path / "lock")

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as http:
            bot = Bot(
                configured, telegram=TelegramClient(configured, client=http)
            )
            await bot.handle_update(_update(1, "/mail"))
            source.add(_item("<same-2@example>", "Same minute two", 1_764_376_401))
            await bot.handle_update(_update(2, "/mail"))

    try:
        original = push.build_sources
        push.build_sources = lambda _settings: [source]
        try:
            asyncio.run(scenario())
        finally:
            push.build_sources = original
        with Storage(configured.db_path) as storage:
            ids = [
                row["id"]
                for row in storage.connection.execute(
                    "SELECT id FROM briefings ORDER BY rowid"
                )
            ]
        assert len(ids) == 2
        assert len(set(ids)) == 2
        for briefing_id in ids:
            assert re.fullmatch(r"\d{8}_\d{6}_[0-9a-f]{4}", briefing_id)
    finally:
        llm.close()
        telegram.close()


class RecordingTelegram:
    def __init__(self):
        self.chunks: list[str] = []
        self.plain: list[str] = []

    async def send_chunks(self, chunks, chat_id=None):
        self.chunks = list(chunks)

    async def send_plain(self, text, chat_id=None):
        self.plain.append(text)


def test_bot_last_splits_long_html_balanced(settings, tmp_path: Path) -> None:
    db = tmp_path / "mailbrief.db"
    content = "<b>" + ("x" * 4000) + "</b>"
    with Storage(db) as storage:
        storage.commit(
            BriefingRecord(
                id="long",
                trigger_type="manual",
                total_count=0,
                summarized_count=0,
                privacy_skipped_count=0,
                noise_skipped_count=0,
                failed_count=0,
                content_text=content,
                push_channel="telegram",
                push_status="sent",
            )
        )
    telegram = RecordingTelegram()
    configured = replace(
        settings,
        telegram_bot_token="bot-token",
        telegram_chat_id="123",
        db_path=db,
    )
    bot = Bot(configured, telegram=telegram)
    asyncio.run(bot._handle_last(123))
    assert len(telegram.chunks) > 1
    assert telegram.plain == []
    for chunk in telegram.chunks:
        assert chunk
        assert _fits(chunk, CHUNK_LIMIT)
        assert chunk.count("<b>") == chunk.count("</b>")
        assert chunk.count("<b>") >= 1


@pytest.mark.parametrize("port", [0, 8383])
def test_http_port_override_reaches_serve(
    monkeypatch, settings, port
) -> None:
    configured = replace(
        settings,
        telegram_bot_token="",
        telegram_chat_id="",
        trigger_token="test-token" if port else "",
        trigger_port=8282,
    )
    captured: dict = {}

    async def fake_serve(settings, *, http_only, http_port):
        captured["settings"] = settings
        captured["http_port"] = http_port
        captured["http_only"] = http_only

    monkeypatch.setattr(
        bot_module.Settings, "from_env", classmethod(lambda cls: configured)
    )
    monkeypatch.setattr(bot_module, "_serve", fake_serve)
    assert (
        bot_module.main(
            ["--http-port", str(port), "--http-host", "10.0.0.1"]
        )
        == 0
    )
    assert captured["http_port"] == port
    assert captured["settings"].trigger_port == port
    assert captured["settings"].trigger_host == "10.0.0.1"


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


@pytest.mark.parametrize(
    ("job_status", "http_status"),
    [("locked", 409), ("delivery_failed", 502), ("commit_failed", 500)],
)
def test_http_trigger_reports_failed_job_status(monkeypatch, settings, job_status, http_status) -> None:
    port = _free_port()
    configured = replace(settings, trigger_port=port, trigger_token="test-token")

    async def run_once(*args, **kwargs):
        return push.JobResult(status=job_status)

    monkeypatch.setattr(push, "run_once", run_once)

    async def scenario():
        trigger = HttpTrigger(configured)
        await trigger.start()
        try:
            async with httpx.AsyncClient() as http:
                return await http.post(
                    f"http://127.0.0.1:{port}/trigger",
                    headers={"Authorization": "Bearer test-token"},
                )
        finally:
            await trigger.stop()

    response = asyncio.run(scenario())
    assert response.status_code == http_status
    assert response.json() == {"ok": False, "status": job_status}


def test_http_trigger_bearer(tmp_path: Path, settings) -> None:
    source = FakeSource(items=[_item("<http-1@example>", "HTTP trigger", 1_764_376_500)])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    port = _free_port()
    configured = _settings(
        settings,
        llm,
        telegram,
        tmp_path / "lock",
        trigger_token="trigger-token",
        trigger_host="127.0.0.1",
        trigger_port=port,
    )

    async def scenario():
        trigger = HttpTrigger(configured)
        await trigger.start()
        try:
            async with httpx.AsyncClient(timeout=20) as http:
                bad = await http.post(
                    f"http://127.0.0.1:{port}/trigger",
                    headers={"Authorization": "Bearer wrong"},
                )
                assert bad.status_code == 401
                good = await http.post(
                    f"http://127.0.0.1:{port}/trigger",
                    headers={"Authorization": "Bearer trigger-token"},
                )
                assert good.status_code == 200
                payload = good.json()
                assert payload["ok"] is True
                assert payload["status"] == "ok"
                assert payload["total"] == 1
        finally:
            await trigger.stop()

    try:
        original = push.build_sources
        push.build_sources = lambda _settings: [source]
        try:
            asyncio.run(scenario())
        finally:
            push.build_sources = original
        assert telegram.call_count >= 1
        with Storage(configured.db_path) as storage:
            assert storage.latest_briefing() is not None
    finally:
        llm.close()
        telegram.close()


def _child_env(
    tmp_path: Path,
    telegram: MockTelegramAPI,
    llm: MockLLM | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(VPS_ROOT / "src"),
            "OPENAI_BASE_URL": (
                f"{llm.base_url}/v1" if llm is not None else "http://127.0.0.1:1/v1"
            ),
            "OPENAI_API_KEY": "test-llm-key",
            "OPENAI_MODEL": "mock-model",
            "MAILBRIEF_RULES_PATH": str(VPS_ROOT / "rules.yaml"),
            "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
            "TELEGRAM_CHAT_ID": "42",
            "MAILBRIEF_TELEGRAM_API_BASE": telegram.base_url,
            "MAILBRIEF_LOCK_PATH": str(tmp_path / "lock"),
            "MAILBRIEF_DB_PATH": str(tmp_path / "mailbrief.db"),
            "GMAIL_IMAP_USER": "gmail-user",
            "GMAIL_IMAP_PASSWORD": "gmail-secret",
            "GMAIL_IMAP_HOST": "127.0.0.1",
            "GMAIL_IMAP_PORT": "1",
        }
    )
    for stale in (
        "MAILBRIEF_STATE_DIR",
        "MAILBRIEF_DATA_DIR",
    ):
        env.pop(stale, None)
    return env


def test_flock_second_process_locked_and_no_push(tmp_path: Path) -> None:
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    lock_path = tmp_path / "lock"
    env = _child_env(tmp_path, telegram, llm)
    holder_code = (
        "import sys,time\n"
        "from mailbrief.lock import ProcessLock\n"
        "lock=ProcessLock(sys.argv[1]); assert lock.acquire()\n"
        "print('ready',flush=True)\n"
        "time.sleep(8)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock_path)],
        cwd=str(VPS_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline().strip()
        assert line == "ready"
        child_code = (
            "import json,sys\n"
            "from mailbrief.cli import main\n"
            "rc=main(['--once'])\n"
            "sys.exit(rc)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", child_code],
            cwd=str(VPS_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 3, result.stderr
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["status"] == "locked"
        assert telegram.call_count == 0
    finally:
        holder.terminate()
        holder.wait(timeout=10)

    # The kernel releases the lock with the process, so a retry succeeds.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from mailbrief.lock import ProcessLock; import sys; "
            "lock=ProcessLock(sys.argv[1]); sys.exit(0 if lock.acquire() else 1)",
            str(lock_path),
        ],
        cwd=str(VPS_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    llm.close()
    telegram.close()


def test_cli_peak_rss_under_80mb(tmp_path: Path) -> None:
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(token=BOT_TOKEN)
    env = _child_env(tmp_path, telegram, llm)
    child_code = (
        "import json,sys\n"
        "from mailbrief.cli import main\n"
        "rc=main(['--once'])\n"
        "hwm=open('/proc/self/status').read().split('VmHWM:')[1].splitlines()[0].split()[0]\n"
        "print(json.dumps({'rc':rc,'peak_rss_kb':int(hwm)}))\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", child_code],
            cwd=str(VPS_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        marker = json.loads(result.stdout.strip().splitlines()[-1])
        assert marker["rc"] == 0
        assert marker["peak_rss_kb"] < 80 * 1024, marker
        # The unreachable IMAP source still delivers one alert without OOM.
        assert telegram.call_count == 1
        print(f"PHASE3_CLI_PEAK_RSS_KB={marker['peak_rss_kb']}")
    finally:
        llm.close()
        telegram.close()


def test_bot_import_baseline_under_35mb() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(VPS_ROOT / "src")
    child_code = (
        "import json\n"
        "import mailbrief.bot\n"
        "hwm=open('/proc/self/status').read().split('VmHWM:')[1].splitlines()[0].split()[0]\n"
        "print(json.dumps({'peak_rss_kb':int(hwm)}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", child_code],
        cwd=str(VPS_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    marker = json.loads(result.stdout.strip().splitlines()[-1])
    assert marker["peak_rss_kb"] < 35 * 1024, marker
    print(f"PHASE3_BOT_IMPORT_RSS_KB={marker['peak_rss_kb']}")
