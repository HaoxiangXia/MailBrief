"""v3 template: ten segments, tiered detail, timezone and segmentation."""

from __future__ import annotations

import html
import re
from zoneinfo import ZoneInfo

from mailbrief.briefing import (
    ACTION_HEADER,
    BriefingRenderer,
    CHECKLIST_HEADER,
    FAILED_HEADER,
    GLOBAL_HEADER,
    IMPORTANT_HEADER,
    INFO_HEADER,
    OVERVIEW_HEADER,
    PRIVACY_HEADER,
    SOURCE_ERROR_HEADER,
    TRUNCATED_MARKER,
    item_text,
    split_html_balanced,
)
from mailbrief.models import ActionChecklistItem
from mailbrief.pipeline import BriefingDraft, DisplayItem
from mailbrief.telegram import strip_html_tags


def _item(
    index: int,
    *,
    status: str = "summarized",
    category: str | None = "info",
    subject: str | None = None,
    points: list[str] | None = None,
    action_item: str | None = None,
    deadline: str | None = None,
    from_addr: str = "sender@example.com",
    from_name: str = "Sender",
    attachments: list[str] | None = None,
    truncated: bool = False,
    received_at: int | None = None,
    failure_reason: str | None = None,
    folded_count: int = 1,
    retry_count: int = 0,
    retry_exhausted: bool = False,
    retry_limit: int = 3,
) -> DisplayItem:
    if points is None:
        points = ["核心结论"] if status == "summarized" else []
    return DisplayItem(
        id=f"item-{index}",
        source_account="gmail",
        from_addr=from_addr,
        from_name=from_name,
        subject=subject or f"Subject {index}",
        status=status,
        category=category,
        summary_points=list(points),
        action_item=action_item,
        deadline=deadline,
        received_at=1_764_000_000 + index if received_at is None else received_at,
        has_attachments=bool(attachments),
        attachment_names=attachments or [],
        is_truncated=truncated,
        folded_count=folded_count,
        failure_reason=failure_reason,
        retry_count=retry_count,
        retry_exhausted=retry_exhausted,
        retry_limit=retry_limit,
    )


def _draft(
    items: list[DisplayItem],
    *,
    source_errors: list[str] | None = None,
    overview: str = "",
    action_items: list[ActionChecklistItem] | None = None,
    display_timezone: str = "Asia/Shanghai",
    **counts: int,
) -> BriefingDraft:
    values = {
        "total_count": len(items),
        "summarized_count": sum(1 for i in items if i.status == "summarized"),
        "privacy_skipped_count": sum(
            1 for i in items if i.status == "skipped_privacy"
        ),
        "noise_skipped_count": 0,
        "failed_count": sum(1 for i in items if i.status == "failed"),
    }
    values.update(counts)
    return BriefingDraft(
        id="20261129_120000_abcd",
        trigger_type="manual",
        items=items,
        source_errors=source_errors or [],
        overview=overview,
        action_items=list(action_items or []),
        display_timezone=display_timezone,
        **values,
    )


def _utf16_len(text: str) -> int:
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def test_ten_segment_order_and_tiered_details() -> None:
    items = [
        _item(
            1,
            category="action_required",
            subject="请确认评审时间",
            points=["周五前回复确认", "评审地点在会议室 A"],
            action_item="回复确认参加",
            deadline="周五 18:00",
            attachments=["schedule.pdf", "photo.jpg"],
        ),
        _item(
            2,
            category="important",
            subject="服务维护通知",
            points=["周日 02:00 停机维护", "预计影响 30 分钟"],
        ),
        _item(3, category="info", subject="周报", points=["本周完成 3 项"], truncated=True),
        _item(
            4,
            status="skipped_privacy",
            category="privacy",
            subject="您的信用卡账单 12345 元",
            from_addr="billing123@bank.example",
        ),
        _item(
            5,
            status="failed",
            category=None,
            subject="Dead letter 777",
            failure_reason="llm_timeout <&>",
        ),
    ]
    checklist = [
        ActionChecklistItem(task="回复评审", deadline="周五 18:00", ref="请确认评审时间"),
        ActionChecklistItem(task="无截止任务"),
    ]
    draft = _draft(
        items,
        source_errors=["outlook: auth_expired"],
        overview="本轮 1 封待办。",
        action_items=checklist,
        total_count=5,
        summarized_count=3,
        privacy_skipped_count=1,
        failed_count=1,
        noise_skipped_count=1,
    )
    text = BriefingRenderer().render_html(draft)

    headers = [
        GLOBAL_HEADER,
        SOURCE_ERROR_HEADER,
        OVERVIEW_HEADER,
        CHECKLIST_HEADER,
        ACTION_HEADER,
        IMPORTANT_HEADER,
        INFO_HEADER,
        PRIVACY_HEADER,
        FAILED_HEADER,
        "📊 总数 5 · 总结 3 · 隐私跳过 1 · 噪音过滤 1 · 待重试 1",
    ]
    positions = [text.index(header) for header in headers]
    assert positions == sorted(positions)

    # Blocks are separated by a blank line, headers are renderer-owned bold.
    assert f"<b>{SOURCE_ERROR_HEADER}</b>\n• outlook: auth_expired" in text
    assert (
        f"<b>{OVERVIEW_HEADER}</b>\n本轮 1 封待办。\n\n"
        f"<b>{CHECKLIST_HEADER}</b>"
    ) in text
    assert "• 回复评审 ⏰ 周五 18:00" in text
    assert "• 无截止任务\n" in text

    action = text[text.index(ACTION_HEADER) : text.index(IMPORTANT_HEADER)]
    assert "<b>请确认评审时间</b>" in action
    assert "• 周五前回复确认" in action
    assert "• 评审地点在会议室 A" in action
    assert "👉 行动: 回复确认参加" in action
    assert "⏰ 截止: 周五 18:00" in action
    assert "📎 附件: schedule.pdf, photo.jpg" in action

    important = text[text.index(IMPORTANT_HEADER) : text.index(INFO_HEADER)]
    assert "• 周日 02:00 停机维护" in important
    assert "• 预计影响 30 分钟" in important
    assert "👉 行动" not in important
    assert "⏰ 截止" not in important

    info = text[text.index(INFO_HEADER) : text.index(PRIVACY_HEADER)]
    assert "<b>周报</b>" in info
    assert info.count("• ") == 1
    assert TRUNCATED_MARKER in info

    privacy = text[text.index(PRIVACY_HEADER) : text.index(FAILED_HEADER)]
    assert "您的信用卡账单" in privacy and "[AMOUNT]" in privacy
    assert "• " not in privacy
    assert not re.search(r"\d{4,8}", privacy), privacy

    failed = text[text.index(FAILED_HEADER) : text.index("📊")]
    assert "Dead letter 777" in failed
    assert "原因: llm_timeout &lt;&amp;&gt;" in failed
    assert "• " not in failed


def test_overview_and_checklist_are_omitted_when_absent() -> None:
    draft = _draft(
        [_item(1, category="info", subject="Only info", points=["hello"])],
        total_count=3,
        summarized_count=1,
        noise_skipped_count=2,
    )
    text = BriefingRenderer().render_html(draft)
    assert OVERVIEW_HEADER not in text
    assert CHECKLIST_HEADER not in text
    assert ACTION_HEADER not in text
    assert IMPORTANT_HEADER not in text
    assert INFO_HEADER in text
    assert "📊 总数 3 · 总结 1 · 隐私跳过 0 · 噪音过滤 2" in text


def test_pure_noise_draft_renders_overview_and_stats() -> None:
    overview = "本轮无重点新邮件，已过滤 5 封噪音邮件。"
    draft = _draft(
        [],
        overview=overview,
        total_count=5,
        summarized_count=0,
        privacy_skipped_count=0,
        noise_skipped_count=5,
        failed_count=0,
    )
    renderer = BriefingRenderer()
    text = renderer.render_html(draft)
    assert text.startswith(GLOBAL_HEADER)
    assert f"<b>{OVERVIEW_HEADER}</b>\n{overview}" in text
    for header in (SOURCE_ERROR_HEADER, ACTION_HEADER, IMPORTANT_HEADER, INFO_HEADER):
        assert header not in text
    assert "📊 总数 5 · 总结 0 · 隐私跳过 0 · 噪音过滤 5" in text
    assert renderer.render_chunks(draft) == [text]


def test_item_text_uses_draft_timezone() -> None:
    item = _item(1, category="info", subject="TZ", points=["p"], received_at=1_764_000_000)
    utc = item_text(item, ZoneInfo("UTC"))
    shanghai = item_text(item, ZoneInfo("Asia/Shanghai"))
    assert "· gmail · 16:00" in utc
    assert "· gmail · 00:00" in shanghai
    assert utc != shanghai

    draft = _draft([item], total_count=1, summarized_count=1)
    utc_text = BriefingRenderer().render_html(
        _draft([item], display_timezone="UTC", total_count=1, summarized_count=1)
    )
    shanghai_text = BriefingRenderer().render_html(draft)
    assert "· gmail · 16:00" in utc_text
    assert "· gmail · 00:00" in shanghai_text


def test_category_boundary_chunks() -> None:
    action_items = [
        _item(
            index,
            category="action_required",
            subject=f"Action_{index}_[]*<&>",
            points=[("alpha_" * 260)],
        )
        for index in range(1, 5)
    ]
    important_items = [
        _item(
            index,
            category="important",
            subject=f"Important_{index}_[]*<&>",
            points=[("beta_" * 260)],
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
    point = marker_start + ("z_" * 2600) + marker_end
    draft = _draft(
        [_item(1, category="info", subject="Long body", points=[point])],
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
                points=["Z" * 1000],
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
                points=["Body _ [ ] * < & > ' \""],
            ),
            _item(
                2,
                status="skipped_privacy",
                category="privacy",
                subject="Bill 12345 <&>",
                from_addr="bill123@bank.example",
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
    assert "[CODE]" in privacy
    assert not re.search(r"\d{4,8}", privacy), privacy


def test_failed_item_without_retry_count_is_rendered() -> None:
    draft = _draft(
        [
            _item(
                1,
                status="failed",
                category=None,
                subject="LLM dead letter",
                failure_reason="llm_schema_error",
            )
        ],
        total_count=1,
        failed_count=1,
    )
    text = BriefingRenderer().render_html(draft)
    assert FAILED_HEADER in text
    assert "LLM dead letter" in text
    assert "原因: llm_schema_error" in text


def test_failed_retry_header_and_exhausted_notice() -> None:
    assert FAILED_HEADER == "⏳ 待总结邮件（下次定时重试）"
    pending = _item(
        1,
        status="failed",
        category=None,
        subject="Still retrying",
        failure_reason="llm_timeout",
        retry_count=2,
        retry_limit=3,
    )
    exhausted = _item(
        2,
        status="failed",
        category=None,
        subject="No more retries",
        failure_reason="llm_timeout",
        retry_count=3,
        retry_limit=3,
    )
    draft = _draft(
        [pending, exhausted],
        total_count=2,
        failed_count=2,
    )
    text = BriefingRenderer().render_html(draft)
    assert f"<b>{FAILED_HEADER}</b>" in text
    assert "📊 总数 2 · 总结 0 · 隐私跳过 0 · 噪音过滤 0 · 待重试 2" in text
    assert text.count("已连续失败 3 轮，后续不再自动重试，请前往原邮箱查看") == 1
    pending_text = item_text(pending, ZoneInfo("Asia/Shanghai"))
    exhausted_text = item_text(exhausted, ZoneInfo("Asia/Shanghai"))
    assert "已连续失败" not in pending_text
    assert "已连续失败 3 轮" in exhausted_text


def test_render_chunks_long_source_errors_respects_small_limit() -> None:
    errors = [f"source-{index}: " + ("E" * 300) for index in range(8)]
    draft = _draft([], total_count=0, source_errors=errors)
    chunks = BriefingRenderer().render_chunks(draft, limit=200)

    assert chunks
    assert all(chunk and len(chunk) <= 200 and _utf16_len(chunk) <= 200 for chunk in chunks)
    assert sum(chunk.count("⚠️ 同步源异常") for chunk in chunks) == 1
    joined = "".join(chunks)
    for index in range(8):
        assert joined.count(f"source-{index}: ") == 1


def test_render_chunks_multi_section_order() -> None:
    draft = _draft(
        [
            _item(1, category="info", subject="Info one", points=["one"]),
            _item(2, category="action_required", subject="Action one", points=["two"]),
            _item(3, category="important", subject="Important one", points=["three"]),
            _item(4, status="skipped_privacy", category="privacy", subject="Private 12345"),
            _item(5, status="failed", category=None, subject="Failed one"),
        ],
        total_count=5,
        summarized_count=3,
        privacy_skipped_count=1,
        failed_count=1,
    )
    chunks = BriefingRenderer().render_chunks(draft, limit=160)
    joined = "\n".join(chunks)
    positions = [
        joined.index(ACTION_HEADER),
        joined.index(IMPORTANT_HEADER),
        joined.index(INFO_HEADER),
        joined.index(PRIVACY_HEADER),
        joined.index(FAILED_HEADER),
    ]
    assert positions == sorted(positions)
    assert all(chunk and len(chunk) <= 160 and _utf16_len(chunk) <= 160 for chunk in chunks)


def test_render_chunks_overview_checklist_and_items_fit_and_balance() -> None:
    overview = "OVERVIEW_START" + ("o" * 1900) + "OVERVIEW_END"
    checklist = [
        ActionChecklistItem(task=f"TASK_{index:02d}_MARKER", deadline=f"D{index}")
        for index in range(30)
    ]
    items = [
        _item(index, category="info", subject=f"ITEM_{index}_START", points=["y" * 1200])
        for index in range(1, 6)
    ]
    draft = _draft(
        items,
        overview=overview,
        action_items=checklist,
        total_count=5,
        summarized_count=5,
    )
    chunks = BriefingRenderer().render_chunks(draft)
    assert len(chunks) > 1
    assert all(chunk and _fits_chunk(chunk) for chunk in chunks)
    for chunk in chunks:
        assert chunk.count("<b>") == chunk.count("</b>")
    joined = "\n".join(chunks)
    assert "OVERVIEW_START" in joined and "OVERVIEW_END" in joined
    assert joined.count(CHECKLIST_HEADER) == 1
    for index in range(30):
        assert joined.count(f"TASK_{index:02d}_MARKER") == 1
    for index in range(1, 6):
        assert joined.count(f"ITEM_{index}_START") == 1


def test_tight_header_budget_moves_item_to_full_chunk() -> None:
    # Preamble (3440-char overview) plus the info header leaves only 3 units
    # for the first item. The renderer must emit the header and start the item
    # at full width: no one-character bold fragments, no split entities.
    draft = _draft(
        [_item(1, category="info", subject="A & B", points=["核心结论"])],
        overview="o" * 3440,
        total_count=1,
        summarized_count=1,
    )
    chunks = BriefingRenderer().render_chunks(draft)
    assert len(chunks) >= 2
    assert all(chunk and _fits_chunk(chunk) for chunk in chunks)
    for chunk in chunks:
        assert chunk.count("<b>") == chunk.count("</b>")
        assert not chunk.endswith("&")
        assert not re.search(r"&[a-z]{0,4}$", chunk)
    assert any(chunk.startswith("<b>A &amp; B</b>") for chunk in chunks)
    joined = "\n".join(chunks)
    assert "A &amp; B" in joined
    assert "<b>A</b>" not in joined
    assert not re.search(r"<b>.{1}</b>", joined)
    positions = [
        joined.index(GLOBAL_HEADER),
        joined.index(OVERVIEW_HEADER),
        joined.index(INFO_HEADER),
        joined.index("📊"),
    ]
    assert positions == sorted(positions)


def _fits_chunk(text: str) -> bool:
    return len(text) <= 3500 and _utf16_len(text) <= 3500


def _visible_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def test_render_chunks_collapses_long_whitespace_and_omits_empty_parts() -> None:
    draft = _draft([_item(1, subject="Before" + " \t" * 4000 + "after")])
    chunks = BriefingRenderer().render_chunks(draft, limit=120)
    assert all(strip_html_tags(chunk).strip() for chunk in chunks)
    assert "Before after" in "\n".join(chunks)
    assert split_html_balanced("<b> &nbsp; </b>") == []


def test_split_html_balanced_long_bold_keeps_tags_paired() -> None:
    text = "<b>" + ("x" * 9000) + "</b>"
    chunks = split_html_balanced(text, 1000)
    assert len(chunks) > 1
    assert all(chunk and _utf16_len(chunk) <= 1000 for chunk in chunks)
    for chunk in chunks:
        assert chunk.count("<b>") == chunk.count("</b>")
    assert "".join(_visible_html(chunk) for chunk in chunks) == "x" * 9000


def test_split_html_balanced_mixed_bold_and_nested_tags() -> None:
    text = (
        "head <b>"
        + ("a" * 3000)
        + "</b> mid <b>"
        + ("b" * 3000)
        + "</b> tail <b><i>"
        + ("y" * 1800)
        + "</i></b> &amp; done"
    )
    chunks = split_html_balanced(text, 400)
    assert chunks
    assert all(chunk and _utf16_len(chunk) <= 400 for chunk in chunks)
    for chunk in chunks:
        assert chunk.count("<b>") == chunk.count("</b>")
        assert chunk.count("<i>") == chunk.count("</i>")
    assert "".join(_visible_html(chunk) for chunk in chunks) == _visible_html(text)


def test_stats_line_includes_noise_category_breakdown() -> None:
    from mailbrief.briefing import stats_line

    draft = _draft(
        [],
        total_count=4,
        summarized_count=0,
        noise_skipped_count=4,
    )
    draft.noise_reasons = {"sender": 1, "domain": 0, "subject": 1, "body": 2}
    line = stats_line(draft)
    assert "噪音过滤 4（发件人正则 1 · 域名正则 0 · 主题关键词 1 · 正文关键词 2）" in line
