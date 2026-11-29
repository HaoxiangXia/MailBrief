"""Phase 3 Telegram delivery tests: HTML stress, fallback, failure, ack gate."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mailbrief.briefing import BriefingRenderer
from mailbrief.config import Settings
from mailbrief.llm import LLMClient
from mailbrief.pipeline import DeliveryReceipt, Pipeline
from mailbrief.telegram import TelegramClient, TelegramError
from mailbrief.worker_api import WorkerAPI

from tests.helpers import FIXTURES_DIR
from tests.support.mock_servers import MockLLM, MockTelegramAPI, MockWorkerAPI

VPS_ROOT = FIXTURES_DIR.parents[1]


def _settings(
    worker: MockWorkerAPI,
    llm: MockLLM,
    telegram: MockTelegramAPI,
    lock_path: Path,
    **overrides,
) -> Settings:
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
        ack_id_retries=2,
    )
    values.update(overrides)
    return Settings(**values)


def _stress_rows(count: int = 15):
    rows = []
    for index in range(count):
        rows.append(
            {
                "id": f"stress-{index}",
                "message_id": f"<stress-{index}@example>",
                "source_account": "gmail",
                "from_addr": "stress@example.com",
                "from_name": "Stress",
                "to_addr": "gmail@mailbrief.example",
                "subject": f"stress_{index}_[]*<&>",
                "body_text": f"body {index}",
                "body_format": "text",
                "is_truncated": 0,
                "has_attachments": 0,
                "attachment_names": None,
                "received_at": 1_764_376_000 + index,
                "status": "pending",
                "retry_count": 0,
            }
        )
    return rows


def _stress_summary(_subject: str) -> dict:
    return {
        "category": "info",
        "one_line_summary": ("A_[]*<&> " * 40)[:300],
        "action_needed": False,
    }


def _utf16_len(text: str) -> int:
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


async def _run(
    settings: Settings,
    *,
    observer=None,
    trigger: str = "manual",
):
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
            try:
                await telegram.send_chunks(chunks)
            except TelegramError as exc:
                return DeliveryReceipt(ok=False, error=exc.reason)
            return DeliveryReceipt(
                ok=True,
                content_text=renderer.render_html(draft),
                push_channel="telegram",
                push_status="sent",
            )

        return await pipeline.run(trigger_type=trigger, delivery=delivery)


def test_over_4000_char_html_stress_all_chunks_200_and_ack_last(tmp_path: Path) -> None:
    worker = MockWorkerAPI(_stress_rows())
    llm = MockLLM(delay=0.0, summary_builder=_stress_summary)
    telegram = MockTelegramAPI()
    settings = _settings(worker, llm, telegram, tmp_path / "lock")
    captured: dict = {}

    def observer(draft, chunks):
        captured["draft"] = draft
        captured["chunks"] = chunks
        # The pipeline must not ack before the delivery callback returns.
        assert worker.ack_count == 0

    try:
        import asyncio

        stats = asyncio.run(_run(settings, observer=observer))
        assert stats.total == 15
        assert stats.summarized == 15
        assert stats.delivered is True
        assert stats.acked is True

        chunks = captured["chunks"]
        assert len(chunks) >= 2
        assert len(telegram.texts) == len(chunks)
        assert all(status == 200 for status in telegram.statuses)
        assert 400 not in telegram.statuses
        assert all(
            len(text) <= 3500 and _utf16_len(text) <= 3500 for text in telegram.texts
        )

        rendered = BriefingRenderer().render_html(captured["draft"])
        assert len(rendered) > 4000
        joined = "\n".join(telegram.texts)
        assert "stress_0_[]*&lt;&amp;&gt;" in joined
        assert "&lt;" in joined and "&amp;" in joined
        assert "A_[]*<&>" not in joined  # raw dynamic markup never sent
        positions = [joined.index(f"stress_{index}_") for index in range(15)]
        assert positions == sorted(positions)

        assert worker.ack_count == 1
        ack = worker.ack_payloads[0]
        assert ack["briefing"]["id"] == stats.briefing_id
        assert len(ack["briefing"]["content_text"]) > 4000
        assert ack["briefing"]["push_status"] == "sent"
    finally:
        worker.close()
        llm.close()
        telegram.close()


def test_html_400_falls_back_to_plain_once_and_still_acks(tmp_path: Path) -> None:
    rows = [
        {
            "id": "fallback-1",
            "message_id": "<fallback-1@example>",
            "source_account": "gmail",
            "from_addr": "fallback@example.com",
            "from_name": "Fallback <&>",
            "to_addr": "gmail@mailbrief.example",
            "subject": "Fallback _ [ ] * < &",
            "body_text": "plain body",
            "body_format": "text",
            "is_truncated": 0,
            "has_attachments": 0,
            "attachment_names": None,
            "received_at": 1_764_376_100,
            "status": "pending",
            "retry_count": 0,
        }
    ]
    worker = MockWorkerAPI(rows)
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(fail_first_400=True)
    settings = _settings(worker, llm, telegram, tmp_path / "lock")
    try:
        import asyncio

        stats = asyncio.run(_run(settings))
        assert stats.delivered is True and stats.acked is True
        assert telegram.statuses == [400, 200]
        assert telegram.call_count == 2
        first, second = telegram.calls
        assert first["payload"].get("parse_mode") == "HTML"
        assert "parse_mode" not in second["payload"]
        plain = second["payload"]["text"]
        assert "<b>" not in plain
        assert "&amp;" not in plain and "&lt;" not in plain
        assert "Fallback" in plain
        assert worker.ack_count == 1
    finally:
        worker.close()
        llm.close()
        telegram.close()


def test_telegram_500_means_no_ack_and_bodies_intact(tmp_path: Path) -> None:
    rows = [
        {
            "id": "fail-1",
            "message_id": "<fail-1@example>",
            "source_account": "gmail",
            "from_addr": "fail@example.com",
            "from_name": "Fail",
            "to_addr": "gmail@mailbrief.example",
            "subject": "Push failure",
            "body_text": "sensitive body content",
            "body_format": "text",
            "is_truncated": 0,
            "has_attachments": 0,
            "attachment_names": None,
            "received_at": 1_764_376_200,
            "status": "pending",
            "retry_count": 0,
        }
    ]
    worker = MockWorkerAPI(rows)
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI(fail_status=500)
    settings = _settings(worker, llm, telegram, tmp_path / "lock")
    try:
        import asyncio

        stats = asyncio.run(_run(settings))
        assert stats.delivered is False
        assert stats.acked is False
        assert stats.delivery_error == "telegram_http_500"
        assert telegram.statuses == [500]
        assert worker.ack_count == 0
        assert worker.bodies_intact(["fail-1"]) is True
    finally:
        worker.close()
        llm.close()
        telegram.close()


def test_telegram_transport_error_raises() -> None:
    settings = Settings(
        api_base_url="http://127.0.0.1:1",
        api_token="test-api-token",
        llm_base_url="http://127.0.0.1:1/v1",
        llm_api_key="test-llm-key",
        llm_model="mock-model",
        rules_path=VPS_ROOT / "rules.yaml",
        telegram_bot_token="test-bot-token",
        telegram_chat_id="42",
        telegram_api_base="http://127.0.0.1:1",
        telegram_timeout=2,
    )
    async def scenario():
        async with httpx.AsyncClient(timeout=2) as http:
            client = TelegramClient(settings, client=http)
            with pytest.raises(TelegramError) as raised:
                await client.send_html_chunk("<b>x</b>")
            return raised.value

    import asyncio

    error = asyncio.run(scenario())
    assert error.reason == "telegram_transport_error"
