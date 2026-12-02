"""Telegram delivery tests: HTML stress, fallback, failure, chunk guard."""

from __future__ import annotations

import asyncio
from dataclasses import fields

import httpx
import pytest

from mailbrief.briefing import BriefingRenderer
from mailbrief.config import Settings
from mailbrief.pipeline import BriefingDraft, DisplayItem
from mailbrief.telegram import TelegramClient, TelegramError

from tests.helpers import FIXTURES_DIR
from tests.support.mock_servers import MockTelegramAPI

VPS_ROOT = FIXTURES_DIR.parents[1]


def _settings(telegram: MockTelegramAPI, **overrides) -> Settings:
    values = dict(
        llm_base_url="http://127.0.0.1:1/v1",
        llm_api_key="test-llm-key",
        llm_model="mock-model",
        rules_path=VPS_ROOT / "rules.yaml",
        telegram_bot_token="test-bot-token",
        telegram_chat_id="42",
        telegram_api_base=telegram.base_url,
        telegram_timeout=5,
    )
    values.update(overrides)
    # core-v2 removes the v1 Worker fields from Settings; stay compatible.
    known = {field.name for field in fields(Settings)}
    return Settings(**{key: value for key, value in values.items() if key in known})


def _item(index: int) -> DisplayItem:
    return DisplayItem(
        id=f"stress-{index}",
        source_account="gmail",
        from_addr="stress@example.com",
        from_name="Stress",
        subject=f"stress_{index}_[]*<&>",
        status="summarized",
        category="info",
        summary_points=[("A_[]*<&> " * 40)[:300]],
        action_item=None,
        deadline=None,
        received_at=1_764_376_000 + index,
        has_attachments=False,
        attachment_names=[],
        is_truncated=False,
    )


def _draft(items: list[DisplayItem]) -> BriefingDraft:
    return BriefingDraft(
        id="briefing-telegram-test",
        trigger_type="manual",
        total_count=len(items),
        summarized_count=len(items),
        privacy_skipped_count=0,
        noise_skipped_count=0,
        failed_count=0,
        items=items,
    )


def _utf16_len(text: str) -> int:
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def test_over_4000_char_html_stress_all_chunks_200_and_ordered() -> None:
    telegram = MockTelegramAPI()
    settings = _settings(telegram)
    draft = _draft([_item(index) for index in range(15)])
    chunks = BriefingRenderer().render_chunks(draft)
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=20) as http:
                client = TelegramClient(settings, client=http)
                return await client.send_chunks(chunks)

        results = asyncio.run(scenario())
        assert len(chunks) >= 2
        assert len(telegram.texts) == len(chunks)
        assert all(result.status == 200 for result in results)
        assert all(status == 200 for status in telegram.statuses)
        assert 400 not in telegram.statuses
        assert all(
            len(text) <= 3500 and _utf16_len(text) <= 3500 for text in telegram.texts
        )

        rendered = BriefingRenderer().render_html(draft)
        assert len(rendered) > 4000
        joined = "\n".join(telegram.texts)
        assert "stress_0_[]*&lt;&amp;&gt;" in joined
        assert "&lt;" in joined and "&amp;" in joined
        assert "A_[]*<&>" not in joined  # raw dynamic markup never sent
        positions = [joined.index(f"stress_{index}_") for index in range(15)]
        assert positions == sorted(positions)
    finally:
        telegram.close()


def test_html_400_falls_back_to_plain_once() -> None:
    telegram = MockTelegramAPI(fail_first_400=True)
    settings = _settings(telegram)
    item = DisplayItem(
        id="fallback-1",
        source_account="gmail",
        from_addr="fallback@example.com",
        from_name="Fallback <&>",
        subject="Fallback _ [ ] * < &",
        status="summarized",
        category="info",
        summary_points=["plain body"],
        action_item=None,
        deadline=None,
        received_at=1_764_376_100,
        has_attachments=False,
        attachment_names=[],
        is_truncated=False,
    )
    chunks = BriefingRenderer().render_chunks(_draft([item]))
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=5) as http:
                client = TelegramClient(settings, client=http)
                return await client.send_chunks(chunks)

        results = asyncio.run(scenario())
        assert [result.status for result in results] == [200]
        assert results[0].fallback is True
        assert telegram.statuses == [400, 200]
        assert telegram.call_count == 2
        first, second = telegram.calls
        assert first["payload"].get("parse_mode") == "HTML"
        assert "parse_mode" not in second["payload"]
        plain = second["payload"]["text"]
        assert "<b>" not in plain
        assert "&amp;" not in plain and "&lt;" not in plain
        assert "Fallback" in plain
    finally:
        telegram.close()


@pytest.mark.parametrize("last_status", [200, 429])
def test_429_retries_twice_with_capped_delays(settings, monkeypatch, last_status) -> None:
    delays = []
    requests = []
    statuses = iter((429, 429, last_status))
    retry_times = iter((4, 90, 90))

    async def sleep(delay):
        delays.append(delay)

    def handler(request):
        requests.append(request.content)
        status = next(statuses)
        return httpx.Response(status, json={
            "ok": status == 200, "parameters": {"retry_after": next(retry_times)},
        })

    monkeypatch.setattr("mailbrief.telegram.asyncio.sleep", sleep)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = TelegramClient(settings, client=http)
            if last_status == 429:
                with pytest.raises(TelegramError, match="telegram_http_429"):
                    await client.send_chunks(["<b>Hello</b>"])
            else:
                assert len(await client.send_chunks(["<b>Hello</b>"])) == 1

    asyncio.run(scenario())
    assert delays == [4, 15]
    assert len(requests) == 3 and len(set(requests)) == 1


@pytest.mark.parametrize("description", ["Bad Request: chat not found", "Bad Request: not enough rights"])
def test_non_html_400_does_not_fallback(settings, description) -> None:
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={"description": description})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = TelegramClient(settings, client=http)
            with pytest.raises(TelegramError, match="telegram_http_400"):
                await client.send_chunks(["<b>Hello</b>"])

    asyncio.run(scenario())
    assert len(calls) == 1


def test_blank_html_chunks_are_never_sent(settings) -> None:
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = TelegramClient(settings, client=http)
            assert len(await client.send_chunks(["", "<b> &nbsp;\n</b>", "<b>Hi</b>"])) == 1
            with pytest.raises(TelegramError, match="telegram_empty_chunk"):
                await client.send_html_chunk("<b> &nbsp;\n</b>")

    asyncio.run(scenario())
    assert len(calls) == 1


def test_telegram_500_raises() -> None:
    telegram = MockTelegramAPI(fail_status=500)
    settings = _settings(telegram)
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=5) as http:
                client = TelegramClient(settings, client=http)
                with pytest.raises(TelegramError) as raised:
                    await client.send_chunks(["<b>x</b>"])
                return raised.value.reason

        assert asyncio.run(scenario()) == "telegram_http_500"
        assert telegram.statuses == [500]
    finally:
        telegram.close()


def test_oversized_chunk_is_rejected_before_sending() -> None:
    telegram = MockTelegramAPI()
    settings = _settings(telegram)
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=5) as http:
                client = TelegramClient(settings, client=http)
                with pytest.raises(TelegramError) as raised:
                    await client.send_chunks(["x" * 3501])
                return raised.value.reason

        assert asyncio.run(scenario()) == "telegram_chunk_too_large"
        assert telegram.call_count == 0
    finally:
        telegram.close()


def test_telegram_transport_error_raises() -> None:
    telegram = MockTelegramAPI()
    settings = _settings(
        telegram,
        telegram_api_base="http://127.0.0.1:1",
        telegram_timeout=2,
    )
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=2) as http:
                client = TelegramClient(settings, client=http)
                with pytest.raises(TelegramError) as raised:
                    await client.send_html_chunk("<b>x</b>")
                return raised.value

        error = asyncio.run(scenario())
        assert error.reason == "telegram_transport_error"
    finally:
        telegram.close()
