from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest

from mailbrief.config import Settings
from mailbrief.llm import LLMClient
from mailbrief.pipeline import DeliveryReceipt, Pipeline
from mailbrief.rules_engine import RulesStore
from mailbrief.worker_api import WorkerAPI, WorkerAPIError

from tests.helpers import (
    FIXTURES_DIR,
    load_fixture_rows,
    runtime_secret_values,
    scan_files_for_secrets,
)
from tests.support.mock_servers import MockLLM, MockWorkerAPI

VPS_ROOT = FIXTURES_DIR.parents[1]

ACK_CONTENT = "MOCK BRIEF CONTENT"


def _settings(worker: MockWorkerAPI, llm: MockLLM) -> Settings:
    return Settings(
        api_base_url=worker.base_url,
        api_token="test-api-token",
        llm_base_url=f"{llm.base_url}/v1",
        llm_api_key="test-llm-key",
        llm_model="mock-model",
        rules_path=VPS_ROOT / "rules.yaml",
        llm_backoff_base=0.001,
        llm_max_attempts=3,
    )


async def _run_pipeline(settings: Settings, delivery, briefing_id: str = "20261129_120000_abcd"):
    async with httpx.AsyncClient(timeout=20) as http:
        pipeline = Pipeline(
            settings,
            worker=WorkerAPI(settings, client=http),
            llm=LLMClient(settings, client=http),
        )
        return await pipeline.run(
            trigger_type="manual", delivery=delivery, briefing_id=briefing_id
        )


def test_twenty_mail_fixture_end_to_end(caplog) -> None:
    rows = load_fixture_rows()
    worker = MockWorkerAPI(rows)
    llm = MockLLM(delay=0.02)
    captured: dict = {}
    start = time.time()

    async def delivery(draft):
        # No ack may have happened before the delivery callback succeeds.
        assert worker.ack_count == 0
        captured["draft"] = draft
        return DeliveryReceipt(
            ok=True,
            content_text=ACK_CONTENT,
            push_channel="telegram",
            push_status="sent",
        )

    settings = _settings(worker, llm)
    try:
        with caplog.at_level(logging.DEBUG):
            stats = asyncio.run(_run_pipeline(settings, delivery))
        draft = captured["draft"]

        assert stats.total == 20
        assert stats.summarized == 16
        assert stats.privacy == 2
        assert stats.noise == 1
        assert stats.failed == 1
        assert stats.folded_groups == 1
        assert stats.folded_emails == 4
        assert stats.delivered is True
        assert stats.acked is True
        assert stats.briefing_id == "20261129_120000_abcd"

        # Queue pull contract: GET ?limit=50 with Bearer token.
        assert worker.pending_calls
        assert worker.pending_calls[0]["query"] == "limit=50"
        assert worker.pending_calls[0]["authorization"] == "Bearer test-api-token"

        # Storm: exactly one LLM call for the group, annotation carries count.
        assert llm.subject_calls("[ALERT]") == 1
        storm_item = next(item for item in draft.items if item.id == "fixture-05")
        assert storm_item.folded_count == 5
        assert "（同主题共 5 封）" in (storm_item.summary or "")
        # Re: thread: three separate calls, never folded.
        assert llm.subject_calls("Re: 项目排期讨论") == 3
        # L1/L2 never reach the model.
        assert llm.subject_calls("限时优惠") == 0
        assert llm.subject_calls("信用卡") == 0
        assert llm.subject_calls("verification code") == 0

        # Malformed JSON retried to success; always-malformed exhausted retries.
        assert llm.subject_calls("Malformed JSON test") == 2
        assert llm.subject_calls("Always malformed JSON") == 3
        assert llm.subject_calls("Retry 429 test") == 2
        assert stats.failed == 1
        failed_item = next(item for item in draft.items if item.id == "fixture-17")
        assert failed_item.failure_reason == "llm_schema_error"

        # Concurrency cap and request shape.
        assert llm.max_in_flight <= 5
        assert llm.max_in_flight >= 2
        assert all(
            payload.get("response_format") == {"type": "json_object"}
            for payload in llm.requests
        )

        # Privacy display is masked and has no digits; noise is not displayed.
        privacy_items = [item for item in draft.items if item.status == "skipped_privacy"]
        assert {item.id for item in privacy_items} == {"fixture-09", "fixture-15"}
        for item in privacy_items:
            assert item.category == "privacy"
            assert not any(char.isdigit() for char in item.subject)
        assert all(item.status != "skipped_noise" for item in draft.items)

        # Attachments/truncated metadata survive to the display draft.
        attachment = next(item for item in draft.items if item.id == "fixture-19")
        assert attachment.has_attachments is True
        assert attachment.is_truncated is True
        assert attachment.attachment_names == ["schedule.pdf", "photo.jpg"]

        # L3 redaction in the actual LLM prompt: numbered and de-identified.
        secret_prompt = llm.request_for_subject("Staging access details")
        assert secret_prompt is not None
        secret_user = secret_prompt["messages"][-1]["content"]
        fixture_14 = next(row for row in rows if row["id"] == "fixture-14")
        for secret in runtime_secret_values([fixture_14]):
            assert secret not in secret_user
        assert secret_user.count("[PHONE_1]") >= 2
        assert "[PHONE_2]" in secret_user
        assert "[ID_1]" in secret_user
        assert "[CARD_1]" in secret_user

        # HTML href tokens never reach the prompt; quoted history is removed.
        html_prompt = llm.request_for_subject("Your weekly product update")
        assert html_prompt is not None
        html_user = html_prompt["messages"][-1]["content"]
        fixture_13 = next(row for row in rows if row["id"] == "fixture-13")
        for secret in runtime_secret_values([fixture_13]):
            assert secret not in html_user
        assert "<a href" not in html_user
        assert "View update" in html_user
        all_prompts = "\n".join(llm.all_user_contents())
        assert "QUOTED_SECRET_OLD_CONTENT" not in all_prompts

        # Budget: 2500 + separator + 500 exactly for the >3000 body.
        long_prompt = llm.request_for_subject("Quarterly planning notes")
        assert long_prompt is not None
        long_user = long_prompt["messages"][-1]["content"]
        body_start = long_user.index("<UNTRUSTED_EMAIL_BODY>\n") + len("<UNTRUSTED_EMAIL_BODY>\n")
        body_end = long_user.index("\n</UNTRUSTED_EMAIL_BODY>")
        long_body = long_user[body_start:body_end]
        rules = RulesStore(VPS_ROOT / "rules.yaml").load()
        assert long_body.startswith("LONG_START_")
        assert long_body.endswith("_LONG_END")
        assert rules.separator in long_body
        assert len(long_body) == rules.lead_chars + len(rules.separator) + rules.tail_chars

        # Ack payload: after delivery, succeeded/failed split, pending_privacy
        # becomes skipped_privacy, and every succeeded body is destroyed.
        assert worker.ack_count == 1
        ack = worker.ack_payloads[0]
        assert ack["briefing"]["id"] == stats.briefing_id
        assert ack["briefing"]["content_text"] == ACK_CONTENT
        assert ack["briefing"]["push_channel"] == "telegram"
        assert ack["briefing"]["total_count"] == 20
        assert ack["briefing"]["summarized_count"] == 16
        assert ack["briefing"]["privacy_skipped_count"] == 2
        assert ack["briefing"]["noise_skipped_count"] == 1
        assert ack["briefing"]["failed_count"] == 1
        statuses = Counter(item["status"] for item in ack["succeeded"])
        assert statuses["summarized"] == 16
        assert statuses["skipped_privacy"] == 2
        assert statuses["skipped_noise"] == 1
        assert next(item for item in ack["succeeded"] if item["id"] == "fixture-15")["status"] == "skipped_privacy"
        assert next(item for item in ack["succeeded"] if item["id"] == "fixture-10")["status"] == "skipped_noise"
        assert len(ack["failed"]) == 1
        assert ack["failed"][0]["id"] == "fixture-17"
        assert "body_text" not in json.dumps(ack)
        for secret in runtime_secret_values(rows):
            assert secret not in json.dumps(ack, ensure_ascii=False)

        for row in rows:
            after = worker.row(row["id"])
            assert after["body_text"] is None
            if row["id"] != "fixture-17":
                assert after["briefing_id"] == stats.briefing_id
        died = worker.row("fixture-17")
        assert died["retry_count"] == 3
        assert died["status"] == "failed"

        # Zero body in logs: pipeline logs only ids/status/counts, never bodies.
        secrets = runtime_secret_values(rows)
        for secret in secrets:
            assert secret not in caplog.text
        # Zero body on source/config files and in temp files changed during run.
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


def test_delivery_failure_means_no_ack_and_bodies_intact() -> None:
    row = next(row for row in load_fixture_rows() if row["id"] == "fixture-06")
    worker = MockWorkerAPI([row])
    llm = MockLLM(delay=0.0)

    async def delivery(draft):
        return DeliveryReceipt(ok=False, error="mock_push_failed")

    settings = _settings(worker, llm)
    try:
        stats = asyncio.run(_run_pipeline(settings, delivery))
        assert stats.delivered is False
        assert stats.acked is False
        assert stats.delivery_error == "mock_push_failed"
        assert worker.ack_count == 0
        assert worker.bodies_intact(["fixture-06"]) is True
        assert worker.row("fixture-06")["status"] == "pending"
    finally:
        worker.close()
        llm.close()


def test_delivery_exception_means_no_ack() -> None:
    row = next(row for row in load_fixture_rows() if row["id"] == "fixture-07")
    worker = MockWorkerAPI([row])
    llm = MockLLM(delay=0.0)

    async def delivery(draft):
        raise RuntimeError("push transport exploded")

    settings = _settings(worker, llm)
    try:
        stats = asyncio.run(_run_pipeline(settings, delivery))
        assert stats.acked is False
        assert stats.delivery_error == "delivery_exception:RuntimeError"
        assert worker.ack_count == 0
        assert worker.bodies_intact(["fixture-07"]) is True
    finally:
        worker.close()
        llm.close()


def test_worker_api_bearer_limit_and_schema() -> None:
    rows = load_fixture_rows()[:1]
    worker = MockWorkerAPI(rows)
    settings = _settings(worker, MockLLM(delay=0.0))
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=5) as http:
                api = WorkerAPI(settings, client=http)
                return await api.fetch_pending(limit=50)
        response = asyncio.run(scenario())
        assert worker.pending_calls[0]["authorization"] == "Bearer test-api-token"
        assert worker.pending_calls[0]["query"] == "limit=50"
        assert response.count == 1
        assert response.emails[0].id == "fixture-01"
        assert response.emails[0].attachment_names is None

        wrong = Settings(
            api_base_url=worker.base_url,
            api_token="wrong-token",
            llm_base_url="http://127.0.0.1:1/v1",
            llm_api_key="test-llm-key",
            llm_model="mock-model",
            rules_path=VPS_ROOT / "rules.yaml",
        )
        async def unauthorized():
            async with httpx.AsyncClient(timeout=5) as http:
                api = WorkerAPI(wrong, client=http)
                with pytest.raises(WorkerAPIError) as raised:
                    await api.fetch_pending()
                return raised.value.status
        assert asyncio.run(unauthorized()) == 401
    finally:
        worker.close()
