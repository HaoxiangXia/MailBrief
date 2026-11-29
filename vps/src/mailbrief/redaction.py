"""L3 per-email numbered redaction (PRD §3.2 F2.2.5).

One `Redactor` instance is created per email and applied to subject then body,
so the same entity keeps the same number and a different entity increments:
`[PHONE_1] ... [PHONE_1] ... [PHONE_2]`, `[ID_1]`, `[CARD_1]`, `[SECRET_1]`.

Overlaps are resolved by earliest start, then longest span, then the category
order declared in rules.yaml (ID before CARD for an 18-digit national ID).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .rules_engine import Rules, RuleLoadError

_AMOUNT_RE = re.compile(
    r"(?:(?:US)?\$|￥|¥)\s*\d+(?:,\d{3})*(?:\.\d{1,2})?"
    r"|\d+(?:,\d{3})*(?:\.\d{1,2})?\s*(?:元|美元|RMB|CNY|USD)",
    re.IGNORECASE,
)
_DIGIT_RE = re.compile(r"\d+")


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    category: str
    value: str
    priority: int


def mask_privacy_subject(subject: str | None) -> str:
    """Mask amounts first, then every remaining digit run, for L2 display."""
    text = subject or ""
    text = _AMOUNT_RE.sub("[AMOUNT]", text)
    text = _DIGIT_RE.sub("[CODE]", text)
    return text


class Redactor:
    def __init__(self, rules: Rules):
        self._rules = rules
        self._placeholders: dict[tuple[str, str], str] = {}
        self._counters: dict[str, int] = {}

    def _placeholder(self, category: str, value: str) -> str:
        category = category.upper()
        key = (category, value)
        existing = self._placeholders.get(key)
        if existing is not None:
            return existing
        number = self._counters.get(category, 0) + 1
        self._counters[category] = number
        placeholder = f"[{category}_{number}]"
        self._placeholders[key] = placeholder
        return placeholder

    def _candidates(self, text: str) -> list[_Candidate]:
        found: list[_Candidate] = []

        url_category = self._rules.url_secret_category
        for match in self._rules.url_param_pattern.finditer(text):
            start, end = match.span("value")
            if end > start:
                found.append(
                    _Candidate(start, end, url_category, match.group("value"), -1)
                )

        for priority, category in enumerate(self._rules.redaction):
            for pattern in category.patterns:
                for match in pattern.finditer(text):
                    if "value" in pattern.groupindex:
                        start, end = match.span("value")
                        value = match.group("value")
                    else:
                        start, end = match.span()
                        value = match.group(0)
                    if end > start and value:
                        found.append(
                            _Candidate(start, end, category.name, value, priority)
                        )
        return found

    def _select(self, candidates: Iterable[_Candidate]) -> list[_Candidate]:
        ordered = sorted(candidates, key=lambda item: (item.start, -(item.end - item.start), item.priority))
        selected: list[_Candidate] = []
        last_end = -1
        for candidate in ordered:
            if candidate.start >= last_end:
                selected.append(candidate)
                last_end = candidate.end
        return selected

    def redact(self, text: str | None) -> str:
        text = text or ""
        if not text:
            return ""
        selected = self._select(self._candidates(text))
        if not selected:
            return text
        pieces: list[str] = []
        cursor = 0
        for candidate in selected:
            pieces.append(text[cursor:candidate.start])
            pieces.append(self._placeholder(candidate.category, candidate.value))
            cursor = candidate.end
        pieces.append(text[cursor:])
        return "".join(pieces)

    def mapping(self) -> dict[tuple[str, str], str]:
        """Read-only view for tests; never log or persist this in production."""
        return dict(self._placeholders)


def apply_budget(
    text: str,
    *,
    max_chars: int,
    lead_chars: int,
    tail_chars: int,
    separator: str,
) -> str:
    """Keep the first `lead_chars` and last `tail_chars` with a separator."""
    if len(text) <= max_chars:
        return text
    return text[:lead_chars] + separator + text[-tail_chars:]


def budget_from_rules(text: str, rules: Rules) -> str:
    return apply_budget(
        text,
        max_chars=rules.max_chars,
        lead_chars=rules.lead_chars,
        tail_chars=rules.tail_chars,
        separator=rules.separator,
    )


__all__ = [
    "Redactor",
    "RuleLoadError",
    "apply_budget",
    "budget_from_rules",
    "mask_privacy_subject",
]
