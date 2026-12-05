"""Briefing template assembly and Telegram-safe segmentation (PRD v3 §3.5).

The renderer is deliberately independent of the transport: it turns a
`BriefingDraft` into escaped HTML and into ordered chunks of at most 3500
characters. Every dynamic value (subject, sender, summary point, action,
deadline, failure reason, attachment name) passes through `html.escape`; only
renderer-owned tags are real markup.

The template has ten ordered segments: global header, source errors, batch
overview, deduplicated checklist, action-required / important / info items,
privacy skips, failed items and the stats footer. Items are rendered with
tiered detail: action/important items show their points plus action/deadline,
info items show their single conclusion, privacy items show no points, and
failed items show their failure reason. `HH:MM` uses the draft timezone.

Chunking rules:
- if the whole brief fits in one message, it is one message;
- otherwise a new message starts at every category boundary;
- items are atomic when they fit; a single oversized item is split at safe
  character boundaries without cutting an escaped entity or a tag;
- the stats footer joins the last message when it fits, otherwise it is its
  own message.

The module never logs or persists a body. Display items arrive already
cleaned/redacted from the pipeline; privacy entries are masked again here as a
defence in depth.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Iterable
from zoneinfo import ZoneInfo

from .html_text import normalize_text
from .redaction import mask_privacy_subject
from .telegram import strip_html_tags

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .pipeline import BriefingDraft, DisplayItem

CHUNK_LIMIT = 3500
# A first item must not be squeezed into a tiny remainder after a section
# header: below this budget the header chunk is emitted and the item starts
# its own chunk at the full limit, so entities and bold tags stay intact.
MIN_ITEM_BUDGET = 64

GLOBAL_HEADER = "📬 <b>MailBrief 智能简报</b>"
SOURCE_ERROR_HEADER = "⚠️ 同步源异常"
OVERVIEW_HEADER = "🧭 本轮概览"
CHECKLIST_HEADER = "✅ 待办清单"
ACTION_HEADER = "🔴 待办 / 需回复"
IMPORTANT_HEADER = "🟡 重要通知"
INFO_HEADER = "🔵 一般资讯"
PRIVACY_HEADER = "🔒 隐私保护已跳过"
FAILED_HEADER = "⏳ 待总结邮件（下次定时重试）"
TRUNCATED_MARKER = "✂️ 原邮件过大已截断"

_ESC = html.escape


def _esc(value: object) -> str:
    return _ESC("" if value is None else normalize_text(str(value)), quote=True)


def _units(text: str) -> int:
    """UTF-16 code units (Telegram counts these, not Python code points)."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _fits(text: str, limit: int) -> bool:
    return len(text) <= limit and _units(text) <= limit


def _safe_prefix_length(text: str, budget: int) -> int:
    """Largest prefix length <= budget in chars and UTF-16 units.

    Never ends inside an ``&entity;`` produced by html.escape, and prefers a
    whitespace/newline boundary when one is reasonably close.
    """
    if not text or budget <= 0:
        return 0
    lo, hi = 1, min(len(text), budget)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(text[:mid]) <= budget and _units(text[:mid]) <= budget:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best <= 0:
        return 0
    # Backtrack to the start of an entity if the cut lands inside one.
    amp = text.rfind("&", 0, best)
    semi = text.rfind(";", 0, best)
    if amp > semi:
        best = amp
    # Never cut a renderer-owned tag in half: move to just after its closing
    # `>` when that still fits, otherwise to the tag start.
    lt = text.rfind("<", 0, best)
    gt = text.rfind(">", 0, best)
    if lt > gt:
        close = text.find(">", lt)
        if close != -1 and close + 1 <= budget and _units(text[: close + 1]) <= budget:
            best = close + 1
        elif lt > 0:
            best = lt
    if best <= 0:
        return 0
    # Prefer a line/word boundary near the end of the window.
    window_start = max(0, best - 240)
    for separator in ("\n", " "):
        cut = text.rfind(separator, window_start, best)
        if cut > 0 and cut >= best // 2:
            best = cut + 1
            break
    return best


def split_html_text(text: str, limit: int) -> list[str]:
    """Split already-escaped inline text into pieces that each fit `limit`."""
    if not text:
        return []
    pieces: list[str] = []
    rest = text
    while rest:
        if _fits(rest, limit):
            pieces.append(rest)
            break
        take = _safe_prefix_length(rest, limit)
        if take <= 0:
            # A single entity longer than the budget: emit one character so
            # the loop always progresses; this is unreachable for 3500.
            take = 1
        pieces.append(rest[:take])
        rest = rest[take:]
    return pieces


_HTML_TAG_RE = re.compile(r"<[^>]*>")
_TAG_NAME_RE = re.compile(r"<\s*/?\s*([A-Za-z][A-Za-z0-9:-]*)")
_VOID_TAGS = frozenset(
    {"br", "hr", "img", "meta", "link", "input", "wbr", "source"}
)


def _tag_name(tag: str) -> str | None:
    match = _TAG_NAME_RE.match(tag)
    return match.group(1).lower() if match else None


def _closing_tag(tag: str) -> str:
    name = _tag_name(tag)
    return f"</{name}>" if name else ""


def _html_parts(text: str) -> Iterable[tuple[str, str]]:
    """Yield `("text"|"tag", value)` while preserving the original order."""
    position = 0
    for match in _HTML_TAG_RE.finditer(text):
        if match.start() > position:
            yield "text", text[position : match.start()]
        yield "tag", match.group(0)
        position = match.end()
    if position < len(text):
        yield "text", text[position:]


def split_html_balanced(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split rendered HTML into Telegram-safe chunks with balanced tags.

    Unlike :func:`split_html_text`, this understands markup: every chunk is
    self-contained, with tags open at a cut closed at the chunk end and
    reopened at the start of the next chunk. Tags (`<b>`, `<a href=...>`,
    etc.) and escaped entities never cross a chunk boundary; void tags such
    as `<br>` are not stacked. Tag overhead is included in `limit`.
    """
    if not text:
        return []
    if _fits(text, limit):
        return [text] if strip_html_tags(text).strip() else []

    chunks: list[str] = []
    open_tags: list[str] = []  # tags open at the current cursor
    chunk_base: list[str] = []  # tags open at the current chunk start
    current: list[str] = []

    def prefix() -> str:
        return "".join(chunk_base)

    def closers(tags: list[str]) -> str:
        return "".join(_closing_tag(tag) for tag in reversed(tags))

    def room() -> int:
        used_chars = len(prefix()) + sum(len(piece) for piece in current) + len(
            closers(open_tags)
        )
        used_units = _units(prefix()) + sum(
            _units(piece) for piece in current
        ) + _units(closers(open_tags))
        return min(limit - used_chars, limit - used_units)

    def flush() -> None:
        nonlocal current, chunk_base
        chunk = prefix() + "".join(current) + closers(open_tags)
        if strip_html_tags(chunk).strip():
            chunks.append(chunk)
        chunk_base = list(open_tags)
        current = []

    def append_text(value: str) -> None:
        nonlocal current
        rest = value
        while rest:
            # An HTML entity is atomic: never split "&amp;" into "&am"+"p;".
            if rest.startswith("&"):
                end = rest.find(";")
                if 0 < end <= 10:
                    entity = rest[: end + 1]
                    candidate = (
                        prefix() + "".join([*current, entity]) + closers(open_tags)
                    )
                    if _fits(candidate, limit):
                        current.append(entity)
                        rest = rest[len(entity) :]
                        continue
                    if current:
                        flush()
                        continue
                    # Tag overhead leaves no room for this entity inside the
                    # formatting: send it as its own plain chunk rather than
                    # splitting the entity. The carried tags reopen later.
                    if _fits(entity, limit):
                        chunks.append(entity)
                        rest = rest[len(entity) :]
                        continue
            available = room()
            if available <= 0:
                if not current:
                    raise ValueError("limit too small for open tag overhead")
                flush()
                continue
            if _fits(rest, available):
                piece, rest = rest, ""
            else:
                take = _safe_prefix_length(rest, available)
                if take <= 0:
                    take = 1
                piece, rest = rest[:take], rest[take:]
            candidate = prefix() + "".join([*current, piece]) + closers(open_tags)
            if _fits(candidate, limit):
                current.append(piece)
            else:
                if not current:
                    raise ValueError("cannot fit HTML text chunk")
                flush()
                rest = piece + rest

    def append_tag(tag: str) -> None:
        nonlocal open_tags, current
        name = _tag_name(tag)
        stack = list(open_tags)
        if tag.startswith("</"):
            for index in range(len(stack) - 1, -1, -1):
                if _tag_name(stack[index]) == name:
                    del stack[index]
                    break
        elif name and name not in _VOID_TAGS and not tag.rstrip().endswith("/>"):
            stack.append(tag)

        candidate = prefix() + "".join([*current, tag]) + closers(stack)
        if _fits(candidate, limit):
            current.append(tag)
            open_tags = stack
            return
        if current:
            flush()
            candidate = prefix() + tag + closers(stack)
            if _fits(candidate, limit):
                current.append(tag)
                open_tags = stack
                return
        # Valid rendered HTML with a sane limit always fits one tag; keeping
        # it is safer than silently dropping markup.
        current.append(tag)
        open_tags = stack

    for kind, value in _html_parts(text):
        if kind == "text":
            append_text(value)
        else:
            append_tag(value)
    flush()
    return chunks


def _is_private(item: "DisplayItem") -> bool:
    return item.status == "skipped_privacy"


def _from_display(item: "DisplayItem", private: bool) -> str:
    name = item.from_name or ""
    addr = item.from_addr or ""
    if private:
        name = mask_privacy_subject(name)
        addr = mask_privacy_subject(addr)
    name_html = _esc(name)
    addr_html = _esc(addr)
    if name_html:
        return f"{name_html} &lt;{addr_html}&gt;"
    return addr_html


def _local_time(item: "DisplayItem", tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(item.received_at, tz).strftime("%H:%M")


def _meta_line(item: "DisplayItem", tz: ZoneInfo, private: bool) -> str:
    return (
        f"{_from_display(item, private)} · {_esc(item.source_account)} · "
        f"{_local_time(item, tz)}"
    )


def _attachments(item: "DisplayItem") -> str:
    return ", ".join(_esc(name) for name in item.attachment_names)


def _display_subject(item: "DisplayItem", private: bool) -> str:
    subject = item.subject or ""
    return mask_privacy_subject(subject) if private else subject


def _retry_notice(item: "DisplayItem") -> str:
    if item.status != "failed":
        return ""
    rounds = int(getattr(item, "retry_count", 0) or 0)
    limit = int(getattr(item, "retry_limit", 0) or 0)
    exhausted = bool(getattr(item, "retry_exhausted", False))
    if not exhausted and not (limit > 0 and rounds >= limit):
        return ""
    if rounds <= 0:
        rounds = limit
    return (
        f"已连续失败 {rounds} 轮，后续不再自动重试，请前往原邮箱查看"
    )


def item_text(item: "DisplayItem", tz: ZoneInfo) -> str:
    """Full escaped HTML for one display item (no splitting).

    `tz` is the draft timezone; it is never defaulted here so every render
    goes through `BriefingDraft.display_timezone`.
    """
    private = _is_private(item)
    lines = [
        f"<b>{_esc(_display_subject(item, private))}</b>",
        _meta_line(item, tz, private),
    ]
    if not private:
        if item.status == "failed":
            reason = item.failure_reason or "未知原因"
            lines.append(f"原因: {_esc(reason)}")
            notice = _retry_notice(item)
            if notice:
                lines.append(notice)
        else:
            lines.extend(f"• {_esc(point)}" for point in item.summary_points)
            if item.action_item:
                lines.append(f"👉 行动: {_esc(item.action_item)}")
            if item.deadline:
                lines.append(f"⏰ 截止: {_esc(item.deadline)}")
    if item.status == "summarized" and item.has_attachments and item.attachment_names:
        lines.append(f"📎 附件: {_attachments(item)}")
    if item.status == "summarized" and item.is_truncated:
        lines.append(TRUNCATED_MARKER)
    return "\n".join(lines)


def _prefix_parts(prefix: str, text: str, limit: int) -> list[str]:
    """Split escaped text so the first piece also fits `prefix`."""
    pieces = split_html_text(text, max(1, limit - len(prefix))) or [""]
    parts = [f"{prefix}{pieces[0]}"]
    for piece in pieces[1:]:
        parts.extend(split_html_text(piece, limit))
    return parts


def _item_atoms(
    item: "DisplayItem", tz: ZoneInfo, limit: int, first_budget: int | None
) -> list[str]:
    """Return atoms for one item, each fitting `limit`.

    A normal item is one atom. An item larger than its available budget (or
    than the message limit) is split at its own line boundaries and then at
    safe character boundaries.
    """
    text = item_text(item, tz)
    budget = first_budget if first_budget is not None else limit
    if _fits(text, budget):
        return [text]

    private = _is_private(item)
    subject_html = _esc(_display_subject(item, private))
    tag_budget = max(1, min(limit, budget) - len("<b></b>"))
    atoms = [
        f"<b>{part}</b>" for part in split_html_text(subject_html, tag_budget)
    ]
    atoms.append(_meta_line(item, tz, private))
    if not private:
        if item.status == "failed":
            reason = item.failure_reason or "未知原因"
            atoms.extend(_prefix_parts("原因: ", _esc(reason), limit))
            notice = _retry_notice(item)
            if notice:
                atoms.extend(split_html_text(notice, limit))
        else:
            for point in item.summary_points:
                atoms.extend(_prefix_parts("• ", _esc(point), limit))
            if item.action_item:
                atoms.extend(
                    _prefix_parts("👉 行动: ", _esc(item.action_item), limit)
                )
            if item.deadline:
                atoms.extend(
                    _prefix_parts("⏰ 截止: ", _esc(item.deadline), limit)
                )
    if item.status == "summarized" and item.has_attachments and item.attachment_names:
        atoms.extend(_prefix_parts("📎 附件: ", _attachments(item), limit))
    if item.status == "summarized" and item.is_truncated:
        atoms.append(TRUNCATED_MARKER)

    # Guarantee every atom fits; escaped text can be split without entities
    # crossing a boundary, and subject atoms stay tag-balanced.
    final: list[str] = []
    for atom in atoms:
        if _fits(atom, limit):
            final.append(atom)
        elif atom.startswith("<b>") and atom.endswith("</b>"):
            inner = split_html_text(atom[3:-4], max(1, limit - len("<b></b>")))
            final.extend(f"<b>{piece}</b>" for piece in inner)
        else:
            final.extend(split_html_text(atom, limit))
    return final


def _sections(draft: "BriefingDraft") -> list[tuple[str, list["DisplayItem"]]]:
    by_category = {
        "action_required": [],
        "important": [],
        "info": [],
    }
    privacy: list["DisplayItem"] = []
    failed: list["DisplayItem"] = []
    for item in draft.items:
        if item.status == "summarized" and item.category in by_category:
            by_category[item.category].append(item)
        elif item.status == "skipped_privacy":
            privacy.append(item)
        elif item.status == "failed":
            failed.append(item)

    sections: list[tuple[str, list["DisplayItem"]]] = []
    for category, header in (
        ("action_required", ACTION_HEADER),
        ("important", IMPORTANT_HEADER),
        ("info", INFO_HEADER),
    ):
        if by_category[category]:
            sections.append((header, by_category[category]))
    if privacy:
        sections.append((PRIVACY_HEADER, privacy))
    if failed:
        sections.append((FAILED_HEADER, failed))
    return sections


_NOISE_REASON_LABELS: tuple[tuple[str, str], ...] = (
    ("sender", "发件人正则"),
    ("domain", "域名正则"),
    ("subject", "主题关键词"),
    ("body", "正文关键词"),
)


def stats_line(draft: "BriefingDraft") -> str:
    noise_detail = ""
    noise_reasons = getattr(draft, "noise_reasons", None)
    if draft.noise_skipped_count and noise_reasons:
        parts = [
            f"{label} {int(noise_reasons.get(key, 0))}"
            for key, label in _NOISE_REASON_LABELS
        ]
        noise_detail = f"（{' · '.join(parts)}）"
    failed = (
        f" · 待重试 {draft.failed_count}" if draft.failed_count else ""
    )
    return (
        f"📊 总数 {draft.total_count} · 总结 {draft.summarized_count} · "
        f"隐私跳过 {draft.privacy_skipped_count} · 噪音过滤 {draft.noise_skipped_count}{noise_detail}"
        f"{failed}"
    )


def _overview_block(draft: "BriefingDraft") -> str:
    if not (draft.overview or "").strip():
        return ""
    return f"<b>{OVERVIEW_HEADER}</b>\n{_esc(draft.overview)}"


def _checklist_block(draft: "BriefingDraft") -> str:
    if not draft.action_items:
        return ""
    lines = [f"<b>{CHECKLIST_HEADER}</b>"]
    for entry in draft.action_items:
        line = f"• {_esc(entry.task)}"
        if entry.deadline:
            line += f" ⏰ {_esc(entry.deadline)}"
        lines.append(line)
    return "\n".join(lines)


def _prologue_blocks(draft: "BriefingDraft") -> list[str]:
    blocks = [GLOBAL_HEADER]
    source_errors = _source_errors_block(draft)
    if source_errors:
        blocks.append(source_errors)
    overview = _overview_block(draft)
    if overview:
        blocks.append(overview)
    checklist = _checklist_block(draft)
    if checklist:
        blocks.append(checklist)
    return blocks


def _section_block(
    header: str, items: Iterable["DisplayItem"], tz: ZoneInfo
) -> str:
    rendered = [f"<b>{header}</b>"]
    rendered.extend(item_text(item, tz) for item in items)
    return "\n\n".join(rendered)


def _source_errors_block(draft: "BriefingDraft") -> str:
    if not draft.source_errors:
        return ""
    lines = [f"<b>{SOURCE_ERROR_HEADER}</b>"]
    lines.extend(f"• {_esc(error)}" for error in draft.source_errors)
    return "\n".join(lines)


class BriefingRenderer:
    """Build the full HTML brief and its ordered Telegram chunks."""

    def render_html(self, draft: "BriefingDraft") -> str:
        tz = ZoneInfo(draft.display_timezone)
        blocks = _prologue_blocks(draft)
        for header, items in _sections(draft):
            blocks.append(_section_block(header, items, tz))
        blocks.append(stats_line(draft))
        return "\n\n".join(blocks)

    def render_chunks(
        self, draft: "BriefingDraft", limit: int = CHUNK_LIMIT
    ) -> list[str]:
        document = self.render_html(draft)
        if _fits(document, limit):
            return [document]

        tz = ZoneInfo(draft.display_timezone)
        sections = _sections(draft)
        preamble = "\n\n".join(_prologue_blocks(draft))

        chunks: list[str] = []

        def emit(text: str) -> None:
            """Append one or more non-empty, balanced chunks."""
            if not strip_html_tags(text).strip():
                return
            if _fits(text, limit):
                chunks.append(text)
            else:
                chunks.extend(split_html_balanced(text, limit))

        # Header, source errors, overview and checklist form the preamble; it
        # is split before any section header is attached. Keeping the last
        # piece pending lets the first section header share its message when
        # room remains, without ever building an oversized "head".
        preamble_parts = split_html_balanced(preamble, limit)
        pending = preamble_parts[-1] if preamble_parts else ""
        for part in preamble_parts[:-1]:
            emit(part)

        first_section = True
        for header, items in sections:
            header_text = f"<b>{header}</b>"
            header_parts = split_html_balanced(header_text, limit)
            if first_section and pending:
                candidate = f"{pending}\n{header_parts[0]}"
                if len(header_parts) == 1 and _fits(candidate, limit):
                    current = [candidate]
                else:
                    emit(pending)
                    for part in header_parts[:-1]:
                        emit(part)
                    current = [header_parts[-1]]
                pending = ""
            else:
                if pending:
                    emit(pending)
                    pending = ""
                for part in header_parts[:-1]:
                    emit(part)
                current = [header_parts[-1]]
            first_section = False

            for index, item in enumerate(items):
                first_budget = None
                if index == 0 and current:
                    used = _units("\n".join(current))
                    remaining = limit - used - 1
                    if remaining < MIN_ITEM_BUDGET:
                        # Too little room after the header: emit it now and
                        # render the item at full width in the next chunk.
                        emit("\n".join(current))
                        current = []
                    else:
                        first_budget = remaining
                for atom in _item_atoms(item, tz, limit, first_budget):
                    candidate = "\n".join([*current, atom])
                    if _fits(candidate, limit):
                        current.append(atom)
                    else:
                        if current:
                            emit("\n".join(current))
                        current = [atom]
            if current:
                emit("\n".join(current))

        if pending:
            emit(pending)

        footer = stats_line(draft)
        footer_parts = (
            [footer] if _fits(footer, limit) else split_html_balanced(footer, limit)
        )
        if footer_parts:
            if chunks and _fits(f"{chunks[-1]}\n\n{footer_parts[0]}", limit):
                chunks[-1] = f"{chunks[-1]}\n\n{footer_parts[0]}"
                footer_parts = footer_parts[1:]
            for part in footer_parts:
                emit(part)
        return chunks


__all__ = [
    "BriefingRenderer",
    "CHUNK_LIMIT",
    "GLOBAL_HEADER",
    "ACTION_HEADER",
    "IMPORTANT_HEADER",
    "INFO_HEADER",
    "PRIVACY_HEADER",
    "FAILED_HEADER",
    "SOURCE_ERROR_HEADER",
    "OVERVIEW_HEADER",
    "CHECKLIST_HEADER",
    "TRUNCATED_MARKER",
    "item_text",
    "split_html_balanced",
    "split_html_text",
    "stats_line",
]
