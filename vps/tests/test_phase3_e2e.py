"""Phase 3 end-to-end: 20-mail fixture -> template -> mock Telegram -> mock /ack."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
from pathlib import Path

import httpx

from mailbrief.briefing import BriefingRenderer, TRUNCATED_MARKER
from mailbrief.config import Settings
from mailbrief.llm import LLMClient
from mailbrief.pipeline import DeliveryReceipt, Pipeline
from mailbrief.telegram import TelegramClient
from mailbrief.worker_api import WorkerAPI

from tests.helpers import (
    FIXTURES_DIR,
    load_fixture_rows,
    runtime_secret_values,
    scan_files_for_secrets,
)
from tests.support.mock_servers import MockLLM, MockTelegramAPI, MockWorkerAPI

VPS_ROOT = FIXTURES_DIR.parents[1]


def _settings(worker, llm, telegram, lock_path: Path) -> Settings:
    return Settings(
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
        ack_id_retries=2,
    )


async def _run(settings, worker, *, trigger="manual", briefing_id=None, observer=None):
    renderer = BriefingRenderer()
    async with httpx.AsyncClient(timeout=20) as http:
        pipeline = Pipeline(
            settings,
            worker=WorkerAPI(settings, client=http),
            llm=LLMClient(settings, client=http),
        )
        telegram = TelegramClient(settings, client=http)

        async def delivery(draft):
            chunks = renderer.render_chunks(draft)
            if observer is not None:
                observer(draft, chunks)
            await telegram.send_chunks(chunks)
            return DeliveryReceipt(
                ok=True,
                content_text=renderer.render_html(draft),
                push_channel="telegram",
                push_status="sent",
            )

        return await pipeline.run(
            trigger_type=trigger, delivery=delivery, briefing_id=briefing_id
        )


def test_twenty_mail_fixture_template_telegram_ack_no_leak(caplog) -> None:
    rows = load_fixture_rows()
    worker = MockWorkerAPI(rows)
    llm = MockLLM(delay=0.01)
    telegram = MockTelegramAPI()
    settings = _settings(worker, llm, telegram, Path(tempfile.mkdtemp()) / "lock")
    captured: dict = {}
    start = time.time()

    def observer(draft, chunks):
        assert worker.ack_count == 0
        captured["draft"] = draft
        captured["chunks"] = chunks

    try:
        with caplog.at_level(logging.DEBUG):
            stats = asyncio.run(_run(settings, worker, observer=observer))
        draft = captured["draft"]
        assert stats.total == 20
        assert stats.summarized == 16
        assert stats.privacy == 2
        assert stats.noise == 1
        assert stats.failed == 1
        assert stats.delivered is True
        assert stats.acked is True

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
        # Worker pending_privacy + VPS skipped_privacy are merged in one section.
        assert "您的信用卡账单" in joined
        assert "Your verification code is [CODE]" in joined
        assert "⚠️ 异常未解析提醒" in joined

        # No fixture secret anywhere in the pushed text, logs or ack JSON.
        secrets = runtime_secret_values(rows)
        for secret in secrets:
            assert secret not in joined
            assert secret not in caplog.text
        assert "QUOTED_SECRET_OLD_CONTENT" not in joined

        assert worker.ack_count == 1
        ack = worker.ack_payloads[0]
        assert ack["briefing"]["id"] == stats.briefing_id
        assert ack["briefing"]["content_text"] == BriefingRenderer().render_html(draft)
        assert "body_text" not in json.dumps(ack)
        for secret in secrets:
            assert secret not in json.dumps(ack, ensure_ascii=False)

        # Body destruction request: every succeeded row is NULL after ack.
        for row in rows:
            after = worker.row(row["id"])
            assert after["body_text"] is None
        died = worker.row("fixture-17")
        assert died["retry_count"] == 3
        assert died["status"] == "failed"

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
        worker.close()
        llm.close()
        telegram.close()


def test_same_second_briefing_id_collision_retries(tmp_path: Path) -> None:
    row = next(row for row in load_fixture_rows() if row["id"] == "fixture-06")
    worker = MockWorkerAPI([row])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    settings = _settings(worker, llm, telegram, tmp_path / "lock")
    fixed = "20261129_120000_abcd"
    try:
        stats_one = asyncio.run(
            _run(settings, worker, briefing_id=fixed)
        )
        assert stats_one.acked is True

        second = dict(row)
        second["id"] = "fixture-06b"
        second["message_id"] = "<fixture-06b@company.example>"
        second["received_at"] = int(row["received_at"]) + 1
        worker.add_row(second)

        # Same explicit id as the first ack: the Worker rejects it atomically;
        # the pipeline must regenerate a 4-hex id and retry.
        stats_two = asyncio.run(
            _run(settings, worker, briefing_id=fixed)
        )
        assert stats_two.acked is True
        assert stats_two.briefing_id != fixed
        assert len(worker.briefing_ids) == 2
        assert worker.ack_count == 2
        assert len(worker.briefings) == 2
        assert len({item["id"] for item in worker.briefings}) == 2
    finally:
        worker.close()
        llm.close()
        telegram.close()
