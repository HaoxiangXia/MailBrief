"""HTML -> readable text, blank-line collapse, quoted-history removal.

Links are never rendered as URLs: only anchor text is extracted, so `href`
query strings (tracking tokens, signatures) cannot reach the LLM. The function
operates on the Worker's already-truncated HTML (<=64KB).
"""

from __future__ import annotations

import re
from html import unescape

from lxml import html as lxml_html

_DROP_TAGS = {
    "head",
    "style",
    "script",
    "svg",
    "noscript",
    "iframe",
    "object",
    "template",
    "meta",
    "link",
}
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
    "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "ul",
}

_ORIGINAL_RE = re.compile(
    r"^\s*-{2,}\s*(?:original message|原始邮件|原始郵件|转发的邮件)\s*-{2,}\s*$",
    re.I,
)
_ON_WROTE_RE = re.compile(r"^\s*On\s+.{1,240}?\s+wrote:\s*$", re.I)
_CN_WROTE_RE = re.compile(r"^\s*(?:在|于).{1,240}?(?:写道|寫道)[:：]\s*$")
_CN_FROM_RE = re.compile(r"^\s*发件人\s*[:：]")
_WS_RE = re.compile(r"[ \t\f\v\u00a0\u200b]+")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_BLOCK_RE = re.compile(
    r"<(script|style|head|svg)\b[^>]*>.*?</\1\s*>", re.I | re.S
)


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _drop(node: object) -> None:
    parent = node.getparent()
    if parent is None:
        node.clear()
    else:
        parent.remove(node)


def _walk(node: object) -> str:
    parts: list[str] = []
    local = _local_name(node.tag)
    block = local in _BLOCK_TAGS
    if block:
        parts.append("\n")
    if node.text:
        parts.append(node.text)
    for child in node:
        parts.append(_walk(child))
    if block:
        parts.append("\n")
    if node.tail:
        parts.append(node.tail)
    return "".join(parts)


def normalize_text(text: str) -> str:
    """Collapse whitespace/blank lines without changing non-whitespace bytes."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RE.sub(" ", text)
    lines = [line.strip() for line in text.split("\n")]
    collapsed = "\n".join(lines)
    collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
    return collapsed.strip("\n").strip()


def strip_quoted_history(text: str) -> str:
    """Drop the first historical-reply marker and everything after it.

    Recognized markers: `-----Original Message-----` (and Chinese variants),
    `On ... wrote:`, `在 ... 写道：`, and the Outlook-style `发件人:` block.
    """
    if not text:
        return ""
    lines = text.split("\n")
    cut = len(lines)
    for index, line in enumerate(lines):
        stripped = line.strip()
        if (
            _ORIGINAL_RE.match(stripped)
            or _ON_WROTE_RE.match(stripped)
            or _CN_WROTE_RE.match(stripped)
            or _CN_FROM_RE.match(stripped)
        ):
            cut = index
            break
    lines = lines[:cut]
    while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith(">")):
        lines.pop()
    return normalize_text("\n".join(lines))


def _fallback_strip_html(raw: str) -> str:
    cleaned = _SCRIPT_BLOCK_RE.sub(" ", raw)
    cleaned = _TAG_RE.sub(" ", cleaned)
    return unescape(cleaned)


def html_to_text(raw: str | None) -> str:
    """Extract readable text, strip hrefs/scripts, collapse blanks, dequote."""
    if not raw or not raw.strip():
        return ""
    text: str
    try:
        tree = lxml_html.fromstring(raw)
        for node in list(tree.iter()):
            if _local_name(node.tag) in _DROP_TAGS:
                _drop(node)
        text = _walk(tree)
    except (lxml_html.etree.ParserError, ValueError, TypeError):
        text = _fallback_strip_html(raw)
    return strip_quoted_history(normalize_text(text))


def plain_text(raw: str | None) -> str:
    """Normalize a Worker `body_format=text` body and remove quoted history."""
    if not raw:
        return ""
    return strip_quoted_history(normalize_text(raw))
