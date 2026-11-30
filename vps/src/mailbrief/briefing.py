"""Briefing template assembly and Telegram-safe segmentation (PRD §3.2 F2.4).

The renderer is deliberately independent of the transport: it turns a
`BriefingDraft` into escaped HTML and into ordered chunks of at most 3500
characters. Every dynamic value (subject, sender, summary, attachment name)
passes through `html.escape`; only renderer-owned tags are real markup.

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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

from .redaction import mask_privacy_subject

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .pipeline import BriefingDraft, DisplayItem

CHUNK_LIMIT = 3500

GLOBAL_HEADER = "📬 <b>MailBrief 智能简报</b>"
ACTION_HEADER = "🔴 待办 / 需回复"
IMPORTANT_HEADER = "🟡 重要通知"
INFO_HEADER = "🔵 一般资讯"
PRIVACY_HEADER = "🔒 隐私保护已跳过"
FAILED_HEADER = "⚠️ 异常未解析提醒"
SOURCE_ERROR_HEADER = "⚠️ 同步源异常"
TRUNCATED_MARKER = "✂️ 原邮件过大已截断"

_ESC = html.escape


def _esc(value: object) -> str:
    return _ESC("" if value is None else str(value), quote=True)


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
    if amp > semi and amp > 0:
        best = amp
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


def _attachments(item: "DisplayItem") -> str:
    return ", ".join(_esc(name) for name in item.attachment_names)


def item_text(item: "DisplayItem") -> str:
    """Full escaped HTML for one display item (no splitting)."""
    private = _is_private(item)
    subject = item.subject or ""
    if private:
        subject = mask_privacy_subject(subject)
        lines = [
            f"<b>{_esc(subject)}</b>",
            f"{_from_display(item, True)} · {_esc(item.source_account)}",
        ]
    else:
        lines = [
            f"<b>{_esc(subject)}</b>",
            f"{_from_display(item, False)} · {_esc(item.source_account)}",
            _esc(item.summary or "（无摘要）"),
        ]
    if item.has_attachments and item.attachment_names:
        lines.append(f"📎 附件: {_attachments(item)}")
    if item.is_truncated:
        lines.append(TRUNCATED_MARKER)
    return "\n".join(lines)


def _item_atoms(
    item: "DisplayItem", limit: int, first_budget: int | None
) -> list[str]:
    """Return atoms for one item, each fitting `limit`.

    A normal item is one atom. An item larger than its available budget (or
    than the message limit) is split at its own line boundaries and then at
    safe character boundaries.
    """
    text = item_text(item)
    budget = first_budget if first_budget is not None else limit
    if _fits(text, budget):
        return [text]

    private = _is_private(item)
    subject = item.subject or ""
    if private:
        subject = mask_privacy_subject(subject)
    subject_html = _esc(subject)
    tag_budget = max(1, limit - len("<b></b>"))
    subject_parts = split_html_text(subject_html, tag_budget)
    atoms: list[str] = []
    for index, part in enumerate(subject_parts):
        atoms.append(f"<b>{part}</b>")
        if index == 0 and first_budget is not None:
            # The first subject line must fit next to the section header.
            if not _fits(atoms[-1], first_budget):
                # Re-split this one part against the smaller budget.
                smaller = split_html_text(part, max(1, first_budget - len("<b></b>")))
                atoms.pop()
                atoms.extend(f"<b>{piece}</b>" for piece in smaller)

    atoms.append(f"{_from_display(item, private)} · {_esc(item.source_account)}")
    if not private:
        atoms.extend(
            split_html_text(_esc(item.summary or "（无摘要）"), limit)
        )
    if item.has_attachments and item.attachment_names:
        prefix = "📎 附件: "
        atoms.extend(
            prefix + piece
            for piece in split_html_text(_attachments(item), max(1, limit - len(prefix)))
        )
    if item.is_truncated:
        atoms.append(TRUNCATED_MARKER)

    # Guarantee every atom fits; the meta line is escaped text and can be
    # split without entities crossing a boundary.
    final: list[str] = []
    for atom in atoms:
        if _fits(atom, limit):
            final.append(atom)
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
            # A failed item is only a dead letter once this run exhausts the
            # third retry (row.retry_count 2 -> ack makes 3).
            if getattr(item, "retry_count", 0) >= 2:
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


def stats_line(draft: "BriefingDraft") -> str:
    failed = (
        f" · 失败 {draft.failed_count}" if draft.failed_count else ""
    )
    return (
        f"📊 总数 {draft.total_count} · 总结 {draft.summarized_count} · "
        f"隐私跳过 {draft.privacy_skipped_count} · 噪音过滤 {draft.noise_skipped_count}"
        f"{failed}"
    )


def _section_block(header: str, items: Iterable["DisplayItem"]) -> str:
    rendered = [f"<b>{header}</b>"]
    rendered.extend(item_text(item) for item in items)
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
        blocks = [GLOBAL_HEADER]
        source_errors = _source_errors_block(draft)
        if source_errors:
            blocks.append(source_errors)
        for header, items in _sections(draft):
            blocks.append(_section_block(header, items))
        blocks.append(stats_line(draft))
        return "\n\n".join(blocks)

    def render_chunks(
        self, draft: "BriefingDraft", limit: int = CHUNK_LIMIT
    ) -> list[str]:
        document = self.render_html(draft)
        if _fits(document, limit):
            return [document]

        sections = _sections(draft)
        source_errors = _source_errors_block(draft)
        base = GLOBAL_HEADER
        if source_errors:
            base = f"{base}\n\n{source_errors}"
        chunks: list[str] = []
        if not _fits(base, limit):
            chunks.extend(split_html_text(base, limit))
            base = ""
        if not sections:
            if base:
                chunks.append(base)
        first_section = True
        for header, items in sections:
            head = (
                f"{base}\n<b>{header}</b>"
                if first_section and base
                else f"<b>{header}</b>"
            )
            first_section = False
            current: list[str] = [head]
            for index, item in enumerate(items):
                first_budget = (
                    max(1, limit - _units(head) - 1) if index == 0 else None
                )
                for atom in _item_atoms(item, limit, first_budget):
                    candidate = "\n".join([*current, atom])
                    if _fits(candidate, limit):
                        current.append(atom)
                    else:
                        if current:
                            chunks.append("\n".join(current))
                        current = [atom]
            if current:
                chunks.append("\n".join(current))

        footer = stats_line(draft)
        if chunks and _fits(f"{chunks[-1]}\n\n{footer}", limit):
            chunks[-1] = f"{chunks[-1]}\n\n{footer}"
        else:
            chunks.append(footer)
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
    "TRUNCATED_MARKER",
    "item_text",
    "split_html_text",
    "stats_line",
]
