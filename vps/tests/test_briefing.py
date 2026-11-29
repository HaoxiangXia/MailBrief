"""Phase 3 template and segmentation unit tests (PRD §3.2 F2.4)."""

from __future__ import annotations

import re

from mailbrief.briefing import (
    ACTION_HEADER,
    BriefingRenderer,
    FAILED_HEADER,
    IMPORTANT_HEADER,
    INFO_HEADER,
    PRIVACY_HEADER,
    TRUNCATED_MARKER,
)
from mailbrief.pipeline import BriefingDraft, DisplayItem


def _item(
    index: int,
    *,
    status: str = "summarized",
    category: str | None = "info",
    subject: str | None = None,
    summary: str | None = None,
    from_addr: str = "sender@example.com",
    from_name: str = "Sender",
    retry_count: int = 0,
    attachments: list[str] | None = None,
    truncated: bool = False,
) -> DisplayItem:
    return DisplayItem(
        id=f"item-{index}",
        source_account="gmail",
        from_addr=from_addr,
        from_name=from_name,
        subject=subject or f"Subject {index}",
        status=status,
        category=category,
        summary=summary,
        action_needed=None,
        received_at=1_764_000_000 + index,
        has_attachments=bool(attachments),
        attachment_names=attachments or [],
        is_truncated=truncated,
        retry_count=retry_count,
    )


def _draft(items: list[DisplayItem], **counts: int) -> BriefingDraft:
    values = {
        "total_count": len(items),
        "summarized_count": sum(1 for i in items if i.status == "summarized"),
        "privacy_skipped_count": sum(1 for i in items if i.status == "skipped_privacy"),
        "noise_skipped_count": 0,
        "failed_count": sum(1 for i in items if i.status == "failed"),
    }
    values.update(counts)
    return BriefingDraft(
        id="20261129_120000_abcd",
        trigger_type="manual",
        items=items,
        **values,
    )


def _utf16_len(text: str) -> int:
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def test_template_order_stats_privacy_merge_markers() -> None:
    items = [
        _item(
            1,
            category="action_required",
            subject="请确认评审时间",
            summary="周五前回复。",
            attachments=["schedule.pdf", "photo.jpg"],
        ),
        _item(2, category="important", subject="服务维护通知", summary="周日维护。"),
        _item(
            3,
            category="info",
            subject="周报",
            summary="本周完成 3 项。",
            truncated=True,
        ),
        _item(
            4,
            status="skipped_privacy",
            category="privacy",
            subject="您的信用卡账单 12345 元",
            from_addr="billing123@bank.example",
            summary=None,
        ),
        _item(
            5,
            status="skipped_privacy",
            category="privacy",
            subject="工资条 98765",
            from_addr="payroll9@bank.example",
            summary=None,
        ),
        _item(
            6,
            status="failed",
            category=None,
            subject="Dead letter 777",
            summary=None,
            retry_count=2,
        ),
        _item(
            7,
            status="failed",
            category=None,
            subject="Will retry 888",
            summary=None,
            retry_count=0,
        ),
    ]
    draft = _draft(items, total_count=9, summarized_count=3, privacy_skipped_count=2, noise_skipped_count=1, failed_count=1)
    text = BriefingRenderer().render_html(draft)

    positions = [
        text.index(ACTION_HEADER),
        text.index(IMPORTANT_HEADER),
        text.index(INFO_HEADER),
        text.index(PRIVACY_HEADER),
        text.index(FAILED_HEADER),
        text.index("📊 总数 9"),
    ]
    assert positions == sorted(positions)
    assert "📎 附件: schedule.pdf, photo.jpg" in text
    assert TRUNCATED_MARKER in text

    privacy_start = text.index(PRIVACY_HEADER)
    privacy_end = text.index(FAILED_HEADER)
    privacy = text[privacy_start:privacy_end]
    assert "信用卡账单" in privacy and "工资条" in privacy
    assert not re.search(r"\d", privacy), privacy

    failed = text[text.index(FAILED_HEADER) : text.index("📊")]
    assert "Dead letter" in failed
    assert "Will retry" not in failed
    assert "📊 总数 9 · 总结 3 · 隐私跳过 2 · 噪音过滤 1" in text


def test_empty_sections_are_omitted_but_stats_remain() -> None:
    draft = _draft(
        [_item(1, category="info", subject="Only info", summary="hello")],
        total_count=3,
        summarized_count=1,
        noise_skipped_count=2,
    )
    text = BriefingRenderer().render_html(draft)
    assert ACTION_HEADER not in text
    assert IMPORTANT_HEADER not in text
    assert INFO_HEADER in text
    assert "📊 总数 3 · 总结 1 · 隐私跳过 0 · 噪音过滤 2" in text


def test_category_boundary_chunks() -> None:
    action_items = [
        _item(
            index,
            category="action_required",
            subject=f"Action_{index}_[]*<&>",
            summary=("alpha_" * 260),
        )
        for index in range(1, 5)
    ]
    important_items = [
        _item(
            index,
            category="important",
            subject=f"Important_{index}_[]*<&>",
            summary=("beta_" * 260),
        )
        for index in range(5, 9)
    ]
    draft = _draft(action_items + important_items, total_count=8, summarized_count=8)
    chunks = BriefingRenderer().render_chunks(draft)

    assert len(chunks) >= 2
    assert all(len(chunk) <= 3500 and _utf16_len(chunk) <= 3500 for chunk in chunks)
    action_chunks = [chunk for chunk in chunks if ACTION_HEADER in chunk]
    important_chunks = [chunk for chunk in chunks if IMPORTANT_HEADER in chunk]
    assert action_chunks and important_chunks
    assert all(IMPORTANT_HEADER not in chunk for chunk in action_chunks)
    # No normal item is cut: each complete subject marker appears in one chunk.
    for index in range(1, 9):
        marker = f"Action_{index}_" if index < 5 else f"Important_{index}_"
        assert sum(marker in chunk for chunk in chunks) == 1


def test_single_oversized_item_splits_safely() -> None:
    marker_start = "OVERSIZE_START"
    marker_end = "OVERSIZE_END"
    summary = marker_start + ("z_" * 2600) + marker_end
    draft = _draft(
        [_item(1, category="info", subject="Long body", summary=summary)],
        total_count=1,
        summarized_count=1,
    )
    chunks = BriefingRenderer().render_chunks(draft)
    assert len(chunks) > 1
    assert all(len(chunk) <= 3500 and _utf16_len(chunk) <= 3500 for chunk in chunks)
    assert any(marker_start in chunk for chunk in chunks)
    assert marker_end in chunks[-1]
    joined = "".join(chunks)
    assert joined.count("z") >= 2600


def test_non_bmp_emoji_header_never_emits_header_only_chunk() -> None:
    # The first section head has two non-BMP emoji, so UTF-16 units exceed
    # len(head) by 2. This subject length made the old len(head) budget emit a
    # header-only chunk at the exact 3500-unit boundary.
    subject = "S" * 3451
    draft = _draft(
        [
            _item(
                1,
                category="action_required",
                subject=subject,
                summary="Z" * 1000,
            )
        ],
        total_count=1,
        summarized_count=1,
    )
    chunks = BriefingRenderer().render_chunks(draft)
    header = (
        f"📬 <b>MailBrief 智能简报</b>\n"
        f"<b>🔴 待办 / 需回复</b>"
    )
    assert all(len(chunk) <= 3500 and _utf16_len(chunk) <= 3500 for chunk in chunks)
    assert header not in chunks


def test_special_characters_are_escaped_and_privacy_digits_masked() -> None:
    draft = _draft(
        [
            _item(
                1,
                category="info",
                subject="Under_score [brackets] *star* <tag> & ampersand",
                summary="Body _ [ ] * < & > ' \"",
            ),
            _item(
                2,
                status="skipped_privacy",
                category="privacy",
                subject="Bill 12345 <&>",
                from_addr="bill123@bank.example",
                summary=None,
            ),
        ],
        total_count=2,
        summarized_count=1,
        privacy_skipped_count=1,
    )
    text = BriefingRenderer().render_html(draft)
    assert "&lt;tag&gt;" in text
    assert "&amp;" in text
    assert "<tag>" not in text
    assert "&lt;&amp;&gt;" in text
    privacy = text[text.index(PRIVACY_HEADER) : text.index("📊")]
    assert not re.search(r"\d", privacy), privacy
