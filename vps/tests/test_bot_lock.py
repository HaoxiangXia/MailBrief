"""Phase 3 bot handlers, HTTP trigger, flock and memory measurements."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from mailbrief.bot import Bot, HttpTrigger
from mailbrief.config import Settings
from mailbrief.telegram import TelegramClient

from tests.helpers import FIXTURES_DIR, load_fixture_rows
from tests.support.mock_servers import MockLLM, MockTelegramAPI, MockWorkerAPI

VPS_ROOT = FIXTURES_DIR.parents[1]


def _settings(worker, llm, telegram, lock_path: Path, **overrides) -> Settings:
    values = dict(
        api_base_url=worker.base_url,
        api_token="test-api-token",
        llm_base_url=f"{llm.base_url}/v1",
        llm_api_key="test-llm-key",
        llm_model="mock-model",
        rules_path=VPS_ROOT / "rules.yaml",
        llm_backoff_base=0.001,
        llm_max_attempts=3,
        telegram_bot_token="test-bot-token",
        telegram_chat_id="42",
        telegram_api_base=telegram.base_url,
        lock_path=lock_path,
        db_path=lock_path.parent / "mailbrief.db",
        ack_id_retries=2,
    )
    values.update(overrides)
    return Settings(**values)


def _row(row_id: str, subject: str, received: int) -> dict:
    return {
        "id": row_id,
        "message_id": f"<{row_id}@example>",
        "source_account": "gmail",
        "from_addr": "bot@example.com",
        "from_name": "Bot Sender",
        "to_addr": "gmail@mailbrief.example",
        "subject": subject,
        "body_text": f"body for {row_id}",
        "body_format": "text",
        "is_truncated": 0,
        "has_attachments": 0,
        "attachment_names": None,
        "received_at": received,
        "status": "pending",
        "retry_count": 0,
    }


def _update(update_id: int, text: str, chat_id: int | str = 42) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": chat_id},
            "text": text,
        },
    }


def test_mail_and_last_handlers(tmp_path: Path) -> None:
    worker = MockWorkerAPI([_row("bot-a", "Bot mail", 1_764_376_300)])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    settings = _settings(worker, llm, telegram, tmp_path / "lock")

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as http:
            bot = Bot(settings, telegram=TelegramClient(settings, client=http))
            await bot.handle_update(_update(1, "/mail"))
            await bot.handle_update(_update(2, "/last"))
            await bot.handle_update(_update(3, "/mail", chat_id=999))

    try:
        asyncio.run(scenario())
        assert worker.ack_count == 1
        assert worker.briefing_ids
        assert telegram.call_count >= 3  # brief chunk(s) + /mail reply + /last
        reply = telegram.texts[-2]
        assert reply.startswith("✅ 简报已推送")
        last = telegram.texts[-1]
        assert "MailBrief" in last
        assert "<b>" not in last
        assert worker.pending_calls
    finally:
        worker.close()
        llm.close()
        telegram.close()


def test_unauthorized_chat_ignored_and_last_without_briefing(tmp_path: Path) -> None:
    worker = MockWorkerAPI([])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    settings = _settings(worker, llm, telegram, tmp_path / "lock")

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as http:
            bot = Bot(settings, telegram=TelegramClient(settings, client=http))
            assert await bot.handle_update(_update(1, "/mail", chat_id=999)) is False
            assert await bot.handle_update(_update(2, "/last", chat_id=42)) is True

    try:
        asyncio.run(scenario())
        assert worker.ack_count == 0
        assert telegram.texts[-1] == "📭 暂无历史简报"
    finally:
        worker.close()
        llm.close()
        telegram.close()


def test_two_mail_same_minute_distinct_ids_no_pk_conflict(tmp_path: Path) -> None:
    worker = MockWorkerAPI([_row("same-1", "Same minute one", 1_764_376_400)])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    settings = _settings(worker, llm, telegram, tmp_path / "lock")

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as http:
            bot = Bot(settings, telegram=TelegramClient(settings, client=http))
            await bot.handle_update(_update(1, "/mail"))
            worker.add_row(_row("same-2", "Same minute two", 1_764_376_401))
            await bot.handle_update(_update(2, "/mail"))

    try:
        asyncio.run(scenario())
        assert worker.ack_count == 2
        assert len(worker.briefing_ids) == 2
        assert worker.briefings
        ids = [item["id"] for item in worker.briefings]
        assert len(set(ids)) == 2
        for briefing_id in ids:
            assert re.fullmatch(r"\d{8}_\d{6}_[0-9a-f]{4}", briefing_id)
    finally:
        worker.close()
        llm.close()
        telegram.close()


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def test_http_trigger_bearer(tmp_path: Path) -> None:
    worker = MockWorkerAPI([_row("http-1", "HTTP trigger", 1_764_376_500)])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    port = _free_port()
    settings = _settings(
        worker,
        llm,
        telegram,
        tmp_path / "lock",
        trigger_token="trigger-token",
        trigger_host="127.0.0.1",
        trigger_port=port,
    )

    async def scenario():
        trigger = HttpTrigger(settings)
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
        asyncio.run(scenario())
        assert worker.ack_count == 1
        assert telegram.call_count >= 1
    finally:
        worker.close()
        llm.close()
        telegram.close()


def _child_env(worker, llm, telegram, lock_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(VPS_ROOT / "src"),
            "MAILBRIEF_API_BASE_URL": worker.base_url,
            "API_TOKEN": "test-api-token",
            "OPENAI_BASE_URL": f"{llm.base_url}/v1",
            "OPENAI_API_KEY": "test-llm-key",
            "OPENAI_MODEL": "mock-model",
            "MAILBRIEF_RULES_PATH": str(VPS_ROOT / "rules.yaml"),
            "TELEGRAM_BOT_TOKEN": "test-bot-token",
            "TELEGRAM_CHAT_ID": "42",
            "MAILBRIEF_TELEGRAM_API_BASE": telegram.base_url,
            "MAILBRIEF_LOCK_PATH": str(lock_path),
            "MAILBRIEF_ACK_ID_RETRIES": "2",
        }
    )
    return env


def test_flock_second_process_locked_and_no_push(tmp_path: Path) -> None:
    worker = MockWorkerAPI(load_fixture_rows()[:1])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    lock_path = tmp_path / "shared.lock"
    env = _child_env(worker, llm, telegram, lock_path)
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
        assert worker.ack_count == 0
        assert worker.pending_calls == []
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
    worker.close()
    llm.close()
    telegram.close()


def test_cli_peak_rss_under_80mb(tmp_path: Path) -> None:
    worker = MockWorkerAPI(load_fixture_rows())
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    env = _child_env(worker, llm, telegram, tmp_path / "lock")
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
        # Expose the measured value to the report's reproducibility run.
        print(f"PHASE3_CLI_PEAK_RSS_KB={marker['peak_rss_kb']}")
    finally:
        worker.close()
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
