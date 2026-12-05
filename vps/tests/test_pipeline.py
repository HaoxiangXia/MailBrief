from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

import pytest

from mailbrief.briefing import BriefingRenderer
from mailbrief.config import Settings
from mailbrief.llm import BatchItemSummary, LLMError
from mailbrief.models import ActionChecklistItem, BatchOverview, LLMResult
from mailbrief.pipeline import (
    ALERT_STATE_KEY,
    BriefingDraft,
    DeliveryReceipt,
    Pipeline,
)
from mailbrief.sources.base import EmailItem, SourceError, SourceFetchResult
from mailbrief.storage import BriefingRecord, EmailRecord, Storage

from tests.helpers import (
    FIXTURES_DIR,
    load_fixture_items,
    load_fixture_rows,
    runtime_secret_values,
    scan_files_for_secrets,
)
from tests.support.mock_servers import MockLLM

VPS_ROOT = FIXTURES_DIR.parents[1]


class FakeLLM:
    def __init__(
        self,
        *,
        summary_points: tuple[str, ...] = ("summary",),
        category: str = "info",
        action_item: str | None = None,
        deadline: str | None = None,
        summarize_error: Exception | None = None,
        batch_error: Exception | None = None,
        batch_overview: str | None = None,
        batch_action_items: tuple[ActionChecklistItem, ...] = (),
    ):
        self.summary_points = list(summary_points)
        self.category = category
        self.action_item = action_item
        self.deadline = deadline
        self.summarize_error = summarize_error
        self.batch_error = batch_error
        self.batch_overview = batch_overview
        self.batch_action_items = list(batch_action_items)
        self.calls: list[tuple[str, str]] = []
        self.batch_calls = 0
        self.batch_items: list[BatchItemSummary] = []
        self.closed = False

    async def summarize(self, *, from_name, from_addr, subject, body):
        self.calls.append((from_addr, subject))
        if self.summarize_error is not None:
            raise self.summarize_error
        return LLMResult(
            category=self.category,
            action_needed=self.category == "action_required",
            summary_points=list(self.summary_points),
            action_item=self.action_item,
            deadline=self.deadline,
        )

    async def synthesize_batch(self, items):
        self.batch_calls += 1
        self.batch_items = list(items)
        if self.batch_error is not None:
            raise self.batch_error
        return BatchOverview(
            overview=self.batch_overview or "本轮概览。",
            action_items=list(self.batch_action_items),
        )

    async def close(self):
        self.closed = True


class FakeSource:
    def __init__(
        self,
        account: str,
        *,
        items: tuple[EmailItem, ...] = (),
        next_cursor: str | None = "cursor-1",
        uidvalidity: str | None = "7",
        error: str | None = None,
        delay: float = 0.0,
        retry_items: dict[str, EmailItem | None] | None = None,
        retry_error: str | None = None,
    ):
        self.account = account
        self.protocol = "graph_delta" if account == "outlook" else "imap_uid"
        self.items = items
        self.next_cursor = next_cursor
        self.uidvalidity = uidvalidity
        self.error = error
        self.delay = delay
        self.retry_items = dict(retry_items or {})
        self.retry_error = retry_error
        self.calls: list[tuple[str | None, str | None, int | None]] = []
        self.max_items_calls: list[int | None] = []
        self.known_message_id_calls: list[object] = []
        self.retry_calls: list[str] = []

    async def fetch(
        self,
        cursor,
        *,
        uidvalidity=None,
        last_sync_at=None,
        max_items=None,
        known_message_id=None,
    ):
        self.calls.append((cursor, uidvalidity, last_sync_at))
        self.max_items_calls.append(max_items)
        self.known_message_id_calls.append(known_message_id)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise SourceError(self.account, self.error)
        return SourceFetchResult(
            account=self.account,
            items=self.items,
            next_cursor=self.next_cursor,
            uidvalidity=self.uidvalidity,
            last_sync_at=123,
        )

    async def fetch_item(self, source_item_id: str):
        self.retry_calls.append(source_item_id)
        if self.retry_error:
            raise SourceError(self.account, self.retry_error)
        return self.retry_items.get(source_item_id)


class Collector:
    def __init__(self, *, ok: bool = True, content: str = "rendered brief"):
        self.ok = ok
        self.content = content
        self.drafts: list[BriefingDraft] = []

    async def __call__(self, draft: BriefingDraft) -> DeliveryReceipt:
        self.drafts.append(draft)
        if not self.ok:
            return DeliveryReceipt(ok=False, error="push_failed")
        return DeliveryReceipt(
            ok=True,
            content_text=self.content,
            push_channel="telegram",
            push_status="sent",
        )


def _item(
    message_id: str,
    *,
    account: str = "outlook",
    subject: str = "Subject",
    received_at: int = 1_700_000_000,
    body: str = "body",
    is_truncated: bool = False,
    attachments: tuple[str, ...] = (),
    source_uid: str | None = None,
    from_addr: str = "sender@example.com",
) -> EmailItem:
    return EmailItem(
        account=account,
        message_id=message_id,
        from_addr=from_addr,
        from_name="Sender",
        to_addrs=("to@example.com",),
        subject=subject,
        received_at=received_at,
        body_text=body,
        is_truncated=is_truncated,
        has_attachments=bool(attachments),
        attachment_names=attachments,
        source_uid=source_uid,
    )


def _run(
    settings: Settings,
    db: Path,
    sources,
    *,
    llm=None,
    delivery=None,
    limit=None,
    clock=time.time,
):
    async def scenario():
        pipeline = Pipeline(
            settings,
            Storage(db),
            sources,
            llm=FakeLLM() if llm is None else llm,
            clock=clock,
        )
        try:
            return await pipeline.run(
                trigger_type="manual", delivery=delivery, limit=limit
            )
        finally:
            await pipeline.close()

    return asyncio.run(scenario())


def _collector_delivery(collector: Collector):
    async def delivery(draft):
        return await collector(draft)

    return delivery


def _fixture_sources() -> list[FakeSource]:
    grouped: dict[str, list[EmailItem]] = defaultdict(list)
    for item in load_fixture_items():
        grouped[item.account].append(item)
    return [
        FakeSource(
            account,
            items=tuple(items),
            next_cursor=f"cursor-{account}",
        )
        for account, items in sorted(grouped.items())
    ]


def test_twenty_mail_fixture_end_to_end(settings, tmp_path, caplog) -> None:
    rows = load_fixture_rows()
    llm = MockLLM(delay=0.02)
    db = tmp_path / "mailbrief.db"
    sources = _fixture_sources()
    collector = Collector(content="MOCK BRIEF CONTENT")
    start = time.time()

    async def scenario():
        tuned = replace(
            settings,
            llm_base_url=f"{llm.base_url}/v1",
            llm_backoff_base=0.001,
        )
        pipeline = Pipeline(tuned, Storage(db), sources)
        try:
            return await pipeline.run(
                trigger_type="manual",
                delivery=_collector_delivery(collector),
                briefing_id="20261129_120000_abcd",
            )
        finally:
            await pipeline.close()

    try:
        with caplog.at_level(logging.DEBUG):
            stats = asyncio.run(scenario())
        draft = collector.drafts[0]

        assert stats.total == 20
        assert stats.summarized == 16
        assert stats.privacy == 2
        assert stats.noise == 1
        assert stats.failed == 1
        assert stats.folded_groups == 1
        assert stats.folded_emails == 4
        assert stats.delivered is True
        assert stats.committed is True
        assert stats.briefing_id == "20261129_120000_abcd"

        # Storm: exactly one LLM call for the group, annotation carries count.
        assert llm.subject_calls("[ALERT]") == 1
        storm_item = next(
            item
            for item in draft.items
            if item.id == "<fixture-05@monitoring.example>"
        )
        assert storm_item.folded_count == 5
        assert storm_item.summary_points[-1].endswith("（同主题共 5 封）")
        # Stage 2 ran once with the 12 summarized representatives and its
        # overview/actions landed on the draft.
        assert llm.batch_calls == 1
        assert draft.overview.startswith("本轮汇总 12 封邮件")
        assert len(draft.action_items) == 1
        assert draft.action_items[0].task.startswith("Reply to the sender")
        assert draft.display_timezone == "Asia/Shanghai"
        assert stats.batch_overview_fallback is False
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
        failed_item = next(
            item
            for item in draft.items
            if item.id == "<fixture-17@internal.example>"
        )
        assert failed_item.failure_reason == "llm_schema_error"
        assert failed_item.summary_points == []
        assert failed_item.action_item is None
        assert failed_item.deadline is None

        # Concurrency cap and request shape.
        assert llm.max_in_flight <= 5
        assert llm.max_in_flight >= 2
        assert all(
            payload.get("response_format") == {"type": "json_object"}
            for payload in llm.requests
        )

        # Privacy display is masked, noise is not displayed. The v2 masker
        # keeps short context digits (11月, Q4, 2FA) and only masks 4-8 digit
        # runs / amounts.
        privacy_items = [
            item for item in draft.items if item.status == "skipped_privacy"
        ]
        assert {item.id for item in privacy_items} == {
            "<fixture-09@bank.example>",
            "<fixture-15@security.example>",
        }
        for item in privacy_items:
            assert item.category == "privacy"
            assert re.search(r"(?<!\d)\d{4,8}(?!\d)", item.subject) is None
        card = next(
            item
            for item in privacy_items
            if item.id == "<fixture-09@bank.example>"
        )
        assert "[AMOUNT]" in card.subject
        assert "12月5日" in card.subject
        assert all(item.status != "skipped_noise" for item in draft.items)

        # Attachments/truncated metadata survive to the display draft.
        attachment = next(
            item
            for item in draft.items
            if item.id == "<fixture-19@company.example>"
        )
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
        body_start = long_user.index("\nBody:\n") + len("\nBody:\n")
        body_end = long_user.index("\n</UNTRUSTED_EMAIL_BODY>")
        long_body = long_user[body_start:body_end]
        from mailbrief.rules_engine import RulesStore

        rules = RulesStore(VPS_ROOT / "rules.yaml").load()
        assert long_body.startswith("LONG_START_")
        assert long_body.endswith("_LONG_END")
        assert rules.separator in long_body
        assert (
            len(long_body)
            == rules.lead_chars + len(rules.separator) + rules.tail_chars
        )

        # One local transaction: briefing, 20 metadata rows, three cursors.
        with Storage(db) as storage:
            latest = storage.latest_briefing()
            assert latest is not None
            assert latest.id == stats.briefing_id
            assert latest.content_text == "MOCK BRIEF CONTENT"
            assert latest.push_channel == "telegram"
            assert latest.total_count == 20
            assert latest.summarized_count == 16
            assert latest.privacy_skipped_count == 2
            assert latest.noise_skipped_count == 1
            assert latest.failed_count == 1
            statuses = Counter(
                row["status"]
                for row in storage.connection.execute(
                    "SELECT status FROM emails"
                )
            )
            assert statuses["summarized"] == 16
            assert statuses["skipped_privacy"] == 2
            assert statuses["skipped_noise"] == 1
            assert statuses["failed"] == 1
            stored = storage.connection.execute(
                "SELECT id, message_id, subject FROM emails "
                "WHERE message_id = ?",
                ("<fixture-09@bank.example>",),
            ).fetchone()
            assert stored is not None
            # PRD §4: `emails.id` is a UUID, `message_id` stays the unique key.
            assert stored["id"] != stored["message_id"]
            assert re.fullmatch(r"[0-9a-f]{32}", stored["id"])
            assert re.search(r"(?<!\d)\d{4,8}(?!\d)", stored["subject"]) is None
            summary_row = storage.connection.execute(
                "SELECT ai_summary FROM emails WHERE message_id = ?",
                ("<fixture-05@monitoring.example>",),
            ).fetchone()
            assert summary_row is not None
            summary_payload = json.loads(summary_row["ai_summary"])
            assert set(summary_payload) == {
                "summary_points",
                "action_item",
                "deadline",
            }
            assert summary_payload["summary_points"][-1].endswith(
                "（同主题共 5 封）"
            )
            failed_row = storage.connection.execute(
                "SELECT ai_summary FROM emails WHERE message_id = ?",
                ("<fixture-17@internal.example>",),
            ).fetchone()
            assert failed_row is not None and failed_row["ai_summary"] is None
            assert storage.get_cursor("gmail").cursor_value == "cursor-gmail"  # type: ignore[union-attr]
            assert storage.get_cursor("outlook").cursor_value == "cursor-outlook"  # type: ignore[union-attr]
            assert storage.get_cursor("qq").cursor_value == "cursor-qq"  # type: ignore[union-attr]

        # Zero body in logs: pipeline logs only ids/status/counts, never bodies.
        secrets = runtime_secret_values(rows)
        for secret in secrets:
            assert secret not in caplog.text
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


def test_multi_source_fetch_runs_concurrently(settings, tmp_path) -> None:
    slow = FakeSource(
        "outlook", items=(_item("<slow@example.com>"),), delay=0.3
    )
    slow_qq = FakeSource(
        "qq", items=(_item("<slow-qq@example.com>", account="qq"),), delay=0.3
    )
    collector = Collector()
    db = tmp_path / "mailbrief.db"
    start = time.monotonic()
    stats = _run(
        settings,
        db,
        [slow, slow_qq],
        delivery=_collector_delivery(collector),
    )
    elapsed = time.monotonic() - start
    assert stats.total == 2
    assert stats.committed is True
    # Every source is capped by settings.max_emails_per_run, not by the run.
    assert slow.max_items_calls == [settings.max_emails_per_run]
    assert slow_qq.max_items_calls == [settings.max_emails_per_run]
    assert all(
        callable(handle)
        for handle in slow.known_message_id_calls
        + slow_qq.known_message_id_calls
    )
    # Two 0.3s sources: serial would take >= 0.6s.
    assert elapsed < 0.55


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
    collector = Collector()
    stats = _run(
        settings, db, [good, bad], delivery=_collector_delivery(collector)
    )
    assert stats.total == 1
    assert stats.source_errors == ["gmail: auth_expired"]
    assert collector.drafts[0].source_errors == ["gmail: auth_expired"]
    assert stats.committed is True
    with Storage(db) as storage:
        assert storage.get_cursor("outlook").cursor_value == "good-cursor"  # type: ignore[union-attr]
        assert storage.get_cursor("gmail") is None


def test_known_message_id_callback_matches_storage_and_dedupe(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    with Storage(db) as storage:
        storage.commit(
            BriefingRecord(
                id="old",
                trigger_type="manual",
                total_count=1,
                summarized_count=1,
                privacy_skipped_count=0,
                noise_skipped_count=0,
                failed_count=0,
                content_text="old brief",
                push_channel="telegram",
                push_status="sent",
            ),
            [
                EmailRecord(
                    id="known-id",
                    message_id="<known@example.com>",
                    source_account="outlook",
                    from_addr="sender@example.com",
                    from_name="Sender",
                    subject="Known",
                    has_attachments=False,
                    attachment_names=(),
                    received_at=1,
                    status="summarized",
                )
            ],
        )

    class ProbeSource(FakeSource):
        def __init__(self):
            super().__init__(
                "outlook",
                items=(
                    _item("<known@example.com>"),
                    _item("<new@example.com>"),
                ),
            )
            self.probe: tuple[bool, bool] | None = None

        async def fetch(
            self,
            cursor,
            *,
            uidvalidity=None,
            last_sync_at=None,
            max_items=None,
            known_message_id=None,
        ):
            if known_message_id is not None:
                self.probe = (
                    known_message_id("<known@example.com>"),
                    known_message_id("<new@example.com>"),
                )
            return await super().fetch(
                cursor,
                uidvalidity=uidvalidity,
                last_sync_at=last_sync_at,
                max_items=max_items,
                known_message_id=known_message_id,
            )

    source = ProbeSource()
    llm = FakeLLM()
    collector = Collector()
    stats = _run(
        settings,
        db,
        [source],
        llm=llm,
        delivery=_collector_delivery(collector),
    )
    assert source.probe == (True, False)
    # The source callback is an optimisation; pipeline pre-dedupe still drops
    # the already-stored message and only one LLM call happens.
    assert stats.total == 1
    assert len(llm.calls) == 1
    with Storage(db) as storage:
        assert storage.existing_message_ids(
            ["<known@example.com>", "<new@example.com>"]
        ) == {"<known@example.com>", "<new@example.com>"}


def test_limit_advances_only_fully_processed_sources(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    cut = FakeSource(
        "outlook",
        items=(
            _item("<one@example.com>", received_at=10),
            _item("<two@example.com>", received_at=20),
        ),
        next_cursor="outlook-cursor",
    )
    full = FakeSource(
        "qq",
        items=(_item("<three@example.com>", account="qq", received_at=5),),
        next_cursor="qq-cursor",
    )
    collector = Collector()
    first = _run(
        settings,
        db,
        [cut, full],
        delivery=_collector_delivery(collector),
        limit=1,
    )
    assert first.total == 1
    # `--limit 1` truncates the pipeline selection but the source cap stays
    # max_emails_per_run (default 100), never narrowed to the CLI limit.
    assert cut.max_items_calls == [settings.max_emails_per_run]
    assert full.max_items_calls == [settings.max_emails_per_run]
    with Storage(db) as storage:
        # The cut source keeps its cursor; the fully processed source advances.
        assert storage.get_cursor("outlook") is None
        assert storage.get_cursor("qq").cursor_value == "qq-cursor"  # type: ignore[union-attr]
        assert storage.existing_message_ids(
            ["<one@example.com>", "<two@example.com>", "<three@example.com>"]
        ) == {"<three@example.com>"}

    second = _run(
        settings,
        db,
        [cut, full],
        delivery=_collector_delivery(collector),
        limit=10,
    )
    assert second.total == 2
    assert cut.max_items_calls == [
        settings.max_emails_per_run,
        settings.max_emails_per_run,
    ]
    with Storage(db) as storage:
        assert storage.get_cursor("outlook").cursor_value == "outlook-cursor"  # type: ignore[union-attr]
        assert storage.existing_message_ids(
            ["<one@example.com>", "<two@example.com>", "<three@example.com>"]
        ) == {
            "<one@example.com>",
            "<two@example.com>",
            "<three@example.com>",
        }


def test_requested_limit_cannot_exceed_configured_cap(settings, tmp_path) -> None:
    settings = replace(settings, max_emails_per_run=1)
    source = FakeSource("outlook", items=(_item("<one>"), _item("<two>")))
    assert _run(settings, tmp_path / "mailbrief.db", [source], limit=100).total == 1


def test_item_is_truncated_reaches_display(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource(
        "outlook", items=(_item("<cut@example.com>", is_truncated=True),)
    )
    collector = Collector()
    stats = _run(
        settings, db, [source], delivery=_collector_delivery(collector)
    )
    assert stats.total == 1
    draft_item = collector.drafts[0].items[0]
    assert draft_item.is_truncated is True
    assert draft_item.summary_points == ["summary"]


def test_identical_source_alerts_are_suppressed_by_cooldown(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    bad = FakeSource("outlook", error="auth_expired")
    collector = Collector()
    tuned = replace(settings, alert_cooldown_seconds=60)
    now = [1000]

    def clock() -> float:
        return float(now[0])

    first = _run(
        tuned,
        db,
        [bad],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    assert first.source_errors == ["outlook: auth_expired"]
    assert first.delivered is True
    assert first.committed is True
    assert len(collector.drafts) == 1

    now[0] = 1030
    second = _run(
        tuned,
        db,
        [bad],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    assert second.alert_suppressed is True
    assert second.delivered is False
    assert second.committed is False
    assert len(collector.drafts) == 1

    now[0] = 1061
    third = _run(
        tuned,
        db,
        [bad],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    assert third.alert_suppressed is False
    assert third.committed is True
    assert len(collector.drafts) == 2
    with Storage(db) as storage:
        assert (
            storage.connection.execute(
                "SELECT COUNT(*) FROM briefings"
            ).fetchone()[0]
            == 2
        )
        state = storage.get_runtime_state(ALERT_STATE_KEY)
        assert state is not None
        assert state.updated_at == 1061


def test_alert_cooldown_suppression_still_saves_healthy_cursor(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    with Storage(db) as storage:
        storage.set_runtime_state(
            ALERT_STATE_KEY, "outlook: auth_expired", updated_at=990
        )
    bad = FakeSource("outlook", error="auth_expired")
    healthy = FakeSource("qq", items=(), next_cursor="qq-new-cursor")
    collector = Collector()
    tuned = replace(settings, alert_cooldown_seconds=60)

    stats = _run(
        tuned,
        db,
        [bad, healthy],
        delivery=_collector_delivery(collector),
        clock=lambda: 1000.0,
    )
    assert stats.alert_suppressed is True
    assert stats.delivered is False
    assert collector.drafts == []
    with Storage(db) as storage:
        cursor = storage.get_cursor("qq")
        assert cursor is not None and cursor.cursor_value == "qq-new-cursor"
        assert storage.get_cursor("outlook") is None


def test_changed_fingerprint_alerts_immediately(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    collector = Collector()
    now = [1000]

    def clock() -> float:
        return float(now[0])

    _run(
        settings,
        db,
        [FakeSource("outlook", error="auth_expired")],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    now[0] = 1001
    changed = _run(
        settings,
        db,
        [
            FakeSource("outlook", error="auth_expired"),
            FakeSource("gmail", error="timeout"),
        ],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    assert changed.alert_suppressed is False
    assert changed.committed is True
    assert len(collector.drafts) == 2


def test_normal_run_updates_fingerprint_before_next_alert(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    collector = Collector()
    now = [1000]

    def clock() -> float:
        return float(now[0])

    good = FakeSource("qq", items=(_item("<ok@example.com>", account="qq"),))
    bad = FakeSource("outlook", error="auth_expired")
    first = _run(
        settings,
        db,
        [good, bad],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    assert first.total == 1
    assert first.source_errors == ["outlook: auth_expired"]
    assert first.committed is True

    now[0] = 1030
    second = _run(
        settings,
        db,
        [good, bad],
        delivery=_collector_delivery(collector),
        clock=clock,
    )
    # The item is deduplicated, so this is an error-only run; the previous
    # successful push already recorded the same fingerprint.
    assert second.total == 0
    assert second.alert_suppressed is True
    assert len(collector.drafts) == 1


def test_delivery_failure_does_not_commit(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<one@example.com>"),))
    collector = Collector(ok=False)
    stats = _run(
        settings, db, [source], delivery=_collector_delivery(collector)
    )
    assert stats.delivered is False
    assert stats.committed is False
    assert stats.delivery_error == "push_failed"
    with Storage(db) as storage:
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None
        assert storage.existing_message_ids(["<one@example.com>"]) == set()


def test_delivery_exception_does_not_commit(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<one@example.com>"),))

    async def delivery(draft):
        raise RuntimeError("push transport exploded")

    stats = _run(settings, db, [source], delivery=delivery)
    assert stats.committed is False
    assert stats.delivery_error == "delivery_exception:RuntimeError"
    with Storage(db) as storage:
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None


@pytest.mark.parametrize(
    "items", [(_item("<one@example.com>"),), ()], ids=["with-mail", "empty"]
)
def test_dry_run_processes_without_commit(settings, tmp_path, items) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=items)
    llm = FakeLLM()
    stats = _run(settings, db, [source], llm=llm, delivery=None)
    assert stats.total == len(items)
    assert stats.summarized == len(items)
    assert stats.delivered is False
    assert stats.committed is False
    assert len(llm.calls) == len(items)
    with Storage(db) as storage:
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None
        assert storage.existing_message_ids(["<one@example.com>"]) == set()


def test_first_run_with_no_items_delivers_briefing_and_saves_cursor(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("qq", items=(), next_cursor="latest-uid")
    collector = Collector()
    stats = _run(
        settings, db, [source], delivery=_collector_delivery(collector)
    )
    assert stats.total == 0
    assert stats.delivered is True and stats.committed is True
    assert len(collector.drafts) == 1
    draft = collector.drafts[0]
    assert draft.total_count == 0
    assert draft.overview == "本轮没有新邮件。"
    assert draft.items == []
    with Storage(db) as storage:
        cursor = storage.get_cursor("qq")
        assert cursor is not None and cursor.cursor_value == "latest-uid"
        briefing = storage.latest_briefing()
        assert briefing is not None and briefing.id == draft.id
        assert briefing.total_count == 0


def test_source_failure_logs_warning(settings, tmp_path, caplog) -> None:
    db = tmp_path / "mailbrief.db"
    bad = FakeSource("outlook", error="auth_expired")
    with caplog.at_level(logging.WARNING, logger="mailbrief.pipeline"):
        _run(settings, db, [bad], delivery=None)
    assert any(
        record.levelno == logging.WARNING
        and "source outlook failed: auth_expired" in record.message
        for record in caplog.records
    )


def test_stage_two_overview_and_actions_reach_draft(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<one@example.com>"),))
    checklist = ActionChecklistItem(
        task="回复 Alice", deadline="12月5日", ref="Subject"
    )
    llm = FakeLLM(
        batch_overview="本轮重点是复盘排期。",
        batch_action_items=(checklist,),
    )
    collector = Collector()

    stats = _run(
        settings, db, [source], llm=llm, delivery=_collector_delivery(collector)
    )

    draft = collector.drafts[0]
    assert stats.summarized == 1
    assert stats.batch_overview_fallback is False
    assert stats.delivered is True and stats.committed is True
    assert llm.batch_calls == 1
    assert draft.overview == "本轮重点是复盘排期。"
    assert draft.action_items == [checklist]
    assert draft.display_timezone == "Asia/Shanghai"
    batch_item = llm.batch_items[0]
    assert batch_item.subject == "Subject"
    assert batch_item.local_time == "06:13"  # 1_700_000_000 in Asia/Shanghai
    assert batch_item.summary_points == ("summary",)


def test_stage_two_failure_degrades_without_blocking_delivery(
    settings, tmp_path, caplog
) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource(
        "outlook", items=(_item("<one@example.com>", subject="Need action"),)
    )
    llm = FakeLLM(
        category="action_required",
        summary_points=("事实一", "事实二"),
        action_item="回复 Alice",
        deadline="12月5日",
        batch_error=LLMError("llm_schema_error"),
    )
    collector = Collector()

    with caplog.at_level(logging.WARNING, logger="mailbrief.pipeline"):
        stats = _run(
            settings,
            db,
            [source],
            llm=llm,
            delivery=_collector_delivery(collector),
        )

    draft = collector.drafts[0]
    assert stats.summarized == 1
    assert stats.failed == 0
    assert stats.batch_overview_fallback is True
    assert stats.delivered is True and stats.committed is True
    assert draft.overview == (
        "本轮共 1 封新邮件：待办 1 封、重要 0 封、一般资讯 0 封。"
    )
    assert draft.action_items == [
        ActionChecklistItem(
            task="回复 Alice", deadline="12月5日", ref="Need action"
        )
    ]
    assert draft.items[0].status == "summarized"
    assert draft.items[0].summary_points == ["事实一", "事实二"]
    assert "llm_schema_error" in caplog.text
    assert "body" not in caplog.text


def test_empty_stage_two_checklist_keeps_stage_one_actions(settings, tmp_path) -> None:
    source = FakeSource("outlook", items=(_item("<task>"),))
    llm = FakeLLM(
        category="action_required", summary_points=("First", "Second"),
        action_item="Reply", deadline="Friday", batch_overview="Overview from Stage 2.",
    )
    collector = Collector()
    stats = _run(settings, tmp_path / "mailbrief.db", [source], llm=llm, delivery=collector)
    draft = collector.drafts[0]
    assert not stats.batch_overview_fallback
    assert draft.overview == "Overview from Stage 2."
    assert draft.action_items == [ActionChecklistItem(task="Reply", deadline="Friday", ref="Subject")]


def test_sender_and_attachment_names_share_the_email_redactor(settings, tmp_path) -> None:
    phone = "138" + "00138000"
    item = replace(
        _item("<metadata>", subject=f"Contact {phone}", attachments=(f"{phone}.txt",)),
        from_name=f"Sender {phone}",
    )
    stage_one_names = []

    class CaptureLLM(FakeLLM):
        async def summarize(self, **kwargs):
            stage_one_names.append(kwargs["from_name"])
            return await super().summarize(**kwargs)

    llm = CaptureLLM()
    collector = Collector()
    db = tmp_path / "mailbrief.db"
    _run(settings, db, [FakeSource("outlook", items=(item,))], llm=llm, delivery=collector)
    assert stage_one_names == ["Sender [PHONE_1]"]
    assert llm.batch_items[0].from_name == "Sender [PHONE_1]"
    display = collector.drafts[0].items[0]
    assert (display.subject, display.from_name, display.attachment_names) == (
        "Contact [PHONE_1]", "Sender [PHONE_1]", ["[PHONE_1].txt"],
    )
    with Storage(db) as storage:
        row = storage.connection.execute("SELECT from_name, attachment_names FROM emails").fetchone()
        assert row["from_name"] == "Sender [PHONE_1]"
        assert json.loads(row["attachment_names"]) == ["[PHONE_1].txt"]


def test_pure_noise_round_still_delivers_and_commits(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource(
        "outlook",
        items=(_item("<noise@example.com>", subject="限时优惠 50% off"),),
        next_cursor="noise-cursor",
    )
    llm = FakeLLM()
    collector = Collector()

    stats = _run(
        settings, db, [source], llm=llm, delivery=_collector_delivery(collector)
    )

    draft = collector.drafts[0]
    assert stats.total == 1
    assert stats.noise == 1
    assert stats.summarized == 0
    assert stats.delivered is True and stats.committed is True
    assert draft.overview == "本轮无重点新邮件，已过滤 1 封噪音邮件。"
    assert draft.items == []
    assert llm.calls == [] and llm.batch_calls == 0
    with Storage(db) as storage:
        assert storage.latest_briefing() is not None
        cursor = storage.get_cursor("outlook")
        assert cursor is not None and cursor.cursor_value == "noise-cursor"


def test_source_errors_alert_every_run_with_zero_cooldown(
    settings, tmp_path
) -> None:
    db = tmp_path / "mailbrief.db"
    tuned = replace(settings, alert_cooldown_seconds=0)
    collector = Collector()
    now = [1000]

    def clock() -> float:
        return float(now[0])

    bad = FakeSource("outlook", error="auth_expired")
    first = _run(
        tuned, db, [bad], delivery=_collector_delivery(collector), clock=clock
    )
    now[0] = 1001
    second = _run(
        tuned, db, [bad], delivery=_collector_delivery(collector), clock=clock
    )

    assert first.alert_suppressed is False
    assert second.alert_suppressed is False
    assert first.delivered is True and first.committed is True
    assert second.delivered is True and second.committed is True
    assert len(collector.drafts) == 2


def test_failed_email_enters_failure_section(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    source = FakeSource("outlook", items=(_item("<one@example.com>"),))
    llm = FakeLLM(summarize_error=LLMError("llm_timeout"))
    collector = Collector()

    stats = _run(
        settings, db, [source], llm=llm, delivery=_collector_delivery(collector)
    )

    draft = collector.drafts[0]
    assert stats.summarized == 0
    assert stats.failed == 1
    assert stats.delivered is True and stats.committed is True
    assert draft.failed_count == 1
    assert draft.overview == "本轮无重点新邮件，待重试 1 封。"
    assert draft.items[0].status == "failed"
    assert draft.items[0].failure_reason == "llm_timeout"
    assert draft.items[0].summary_points == []
    assert llm.batch_calls == 0


def test_failed_retry_succeeds_and_updates_existing_row(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    original = _item(
        "<retry@example.com>", source_uid="graph-1", body="original body"
    )
    first = _run(
        settings,
        db,
        [FakeSource("outlook", items=(original,))],
        llm=FakeLLM(summarize_error=LLMError("llm_timeout")),
        delivery=Collector(),
    )
    assert first.failed == 1
    with Storage(db) as storage:
        row = storage.connection.execute(
            "SELECT status, retry_count, source_item_id FROM emails "
            "WHERE message_id = ?",
            ("<retry@example.com>",),
        ).fetchone()
        assert row["status"] == "failed"
        assert row["retry_count"] == 1
        assert row["source_item_id"] == "graph-1"

    refetched = _item(
        "<retry@example.com>", source_uid="graph-1", body="refetched body"
    )
    source = FakeSource(
        "outlook", items=(), retry_items={"graph-1": refetched}
    )
    collector = Collector()
    llm = FakeLLM(summary_points=("recovered",))
    second = _run(
        settings,
        db,
        [source],
        llm=llm,
        delivery=_collector_delivery(collector),
    )
    assert second.total == 1
    assert second.retried == 1
    assert second.summarized == 1
    assert second.failed == 0
    assert source.retry_calls == ["graph-1"]
    draft = collector.drafts[0]
    assert draft.items[0].status == "summarized"
    assert draft.items[0].summary_points == ["recovered"]
    with Storage(db) as storage:
        row = storage.connection.execute(
            "SELECT status, retry_count, category, ai_summary, briefing_id "
            "FROM emails WHERE message_id = ?",
            ("<retry@example.com>",),
        ).fetchone()
        assert row["status"] == "summarized"
        assert row["retry_count"] == 1
        assert row["category"] == "info"
        assert json.loads(row["ai_summary"])["summary_points"] == ["recovered"]
        assert row["briefing_id"] == second.briefing_id


def test_retry_failure_hits_limit_then_stops_retrying(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    original = _item("<retry@example.com>", source_uid="graph-1")
    _run(
        settings,
        db,
        [FakeSource("outlook", items=(original,))],
        llm=FakeLLM(summarize_error=LLMError("llm_timeout")),
        delivery=Collector(),
    )

    refetched = _item("<retry@example.com>", source_uid="graph-1")
    for expected_count in (2, 3):
        source = FakeSource(
            "outlook", items=(), retry_items={"graph-1": refetched}
        )
        collector = Collector()
        stats = _run(
            settings,
            db,
            [source],
            llm=FakeLLM(summarize_error=LLMError("llm_timeout")),
            delivery=_collector_delivery(collector),
        )
        assert source.retry_calls == ["graph-1"]
        assert stats.failed == 1
        with Storage(db) as storage:
            row = storage.connection.execute(
                "SELECT status, retry_count FROM emails "
                "WHERE message_id = ?",
                ("<retry@example.com>",),
            ).fetchone()
            assert row["retry_count"] == expected_count
        if expected_count == 2:
            assert row["status"] == "failed"
            assert "已连续失败" not in BriefingRenderer().render_html(
                collector.drafts[0]
            )
        else:
            assert row["status"] == "permanently_failed"
            assert stats.retry_exhausted == 1
            text = BriefingRenderer().render_html(collector.drafts[0])
            assert (
                "已连续失败 3 轮，后续不再自动重试，请前往原邮箱查看"
                in text
            )

    final_source = FakeSource(
        "outlook", items=(), retry_items={"graph-1": refetched}
    )
    final_collector = Collector()
    final = _run(
        settings,
        db,
        [final_source],
        llm=FakeLLM(),
        delivery=_collector_delivery(final_collector),
    )
    assert final_source.retry_calls == []
    assert final.total == 0
    assert final.failed == 0
    assert final_collector.drafts[0].overview == "本轮没有新邮件。"
    with Storage(db) as storage:
        row = storage.connection.execute(
            "SELECT status, retry_count FROM emails WHERE message_id = ?",
            ("<retry@example.com>",),
        ).fetchone()
        assert row["status"] == "permanently_failed"
        assert row["retry_count"] == 3


def test_deleted_source_message_marks_permanently_failed(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    original = _item("<gone@example.com>", source_uid="graph-gone")
    _run(
        settings,
        db,
        [FakeSource("outlook", items=(original,))],
        llm=FakeLLM(summarize_error=LLMError("llm_timeout")),
        delivery=Collector(),
    )

    source = FakeSource(
        "outlook", items=(), retry_items={"graph-gone": None}
    )
    collector = Collector()
    stats = _run(
        settings,
        db,
        [source],
        llm=FakeLLM(),
        delivery=_collector_delivery(collector),
    )
    assert source.retry_calls == ["graph-gone"]
    assert stats.total == 0
    assert stats.failed == 0
    assert collector.drafts[0].overview == "本轮没有新邮件。"
    with Storage(db) as storage:
        row = storage.connection.execute(
            "SELECT status, retry_count FROM emails WHERE message_id = ?",
            ("<gone@example.com>",),
        ).fetchone()
        assert row["status"] == "permanently_failed"
        assert row["retry_count"] == 1


def test_folded_group_failure_is_displayed_once(settings, tmp_path) -> None:
    db = tmp_path / "mailbrief.db"
    items = (
        _item(
            "<storm-1@example.com>",
            subject="Alert storm",
            received_at=10,
            source_uid="graph-1",
        ),
        _item(
            "<storm-2@example.com>",
            subject="Alert storm",
            received_at=20,
            source_uid="graph-2",
        ),
    )
    llm = FakeLLM(summarize_error=LLMError("llm_timeout"))
    collector = Collector()
    stats = _run(
        settings,
        db,
        [FakeSource("outlook", items=items)],
        llm=llm,
        delivery=_collector_delivery(collector),
    )
    assert stats.failed == 2
    assert stats.folded_groups == 1
    assert stats.folded_emails == 1
    assert len(llm.calls) == 1
    draft = collector.drafts[0]
    assert len(draft.items) == 1
    assert draft.items[0].status == "failed"
    with Storage(db) as storage:
        rows = storage.connection.execute(
            "SELECT status, retry_count FROM emails ORDER BY message_id"
        ).fetchall()
        assert [row["status"] for row in rows] == ["failed", "failed"]
        assert [row["retry_count"] for row in rows] == [1, 1]


def test_folded_group_success_is_displayed_once(settings, tmp_path) -> None:
    items = (
        _item(
            "<ok-storm-1@example.com>",
            subject="Status update",
            received_at=10,
            source_uid="graph-1",
        ),
        _item(
            "<ok-storm-2@example.com>",
            subject="Status update",
            received_at=20,
            source_uid="graph-2",
        ),
    )
    llm = FakeLLM(summary_points=("done",))
    collector = Collector()
    stats = _run(
        settings,
        tmp_path / "mailbrief.db",
        [FakeSource("outlook", items=items)],
        llm=llm,
        delivery=_collector_delivery(collector),
    )
    assert stats.summarized == 2
    assert stats.folded_groups == 1
    assert stats.folded_emails == 1
    assert len(llm.calls) == 1
    draft = collector.drafts[0]
    assert len(draft.items) == 1
    assert draft.items[0].folded_count == 2
    assert draft.items[0].summary_points[-1].endswith("（同主题共 2 封）")


def test_retry_rounds_one_marks_first_failure_permanent(settings, tmp_path) -> None:
    tuned = replace(settings, llm_retry_rounds=1)
    collector = Collector()
    stats = _run(
        tuned,
        tmp_path / "mailbrief.db",
        [FakeSource("outlook", items=(_item("<one@example.com>", source_uid="g1"),))],
        llm=FakeLLM(summarize_error=LLMError("llm_timeout")),
        delivery=_collector_delivery(collector),
    )
    assert stats.retry_exhausted == 1
    text = BriefingRenderer().render_html(collector.drafts[0])
    assert "已连续失败 1 轮，后续不再自动重试，请前往原邮箱查看" in text
