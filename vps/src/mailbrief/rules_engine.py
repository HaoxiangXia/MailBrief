"""Hot-loadable single rule center (PRD §3.2 F2.2).

`rules.yaml` is the only place L1/L2 classification, L3 entity patterns, the
body budget and storm-fold prefixes are defined. `RulesStore` reloads it when
mtime or size changes, so operators can edit the file between cron runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


class RuleLoadError(RuntimeError):
    pass


@dataclass(frozen=True)
class MatchRules:
    sender: tuple[re.Pattern[str], ...]
    domain: tuple[re.Pattern[str], ...]
    subject_patterns: tuple[re.Pattern[str], ...]
    body_patterns: tuple[re.Pattern[str], ...]
    subject_keywords: tuple[str, ...]
    body_keywords: tuple[str, ...]

    def matched_reason(self, from_addr: str, subject: str, body: str) -> str | None:
        addr = (from_addr or "").casefold()
        domain = addr.rsplit("@", 1)[-1] if "@" in addr else ""
        if any(pattern.search(addr) for pattern in self.sender):
            return "sender"
        if domain and any(pattern.search(domain) for pattern in self.domain):
            return "domain"
        subject_text = subject or ""
        body_text = body or ""
        if any(pattern.search(subject_text) for pattern in self.subject_patterns):
            return "subject"
        if any(pattern.search(body_text) for pattern in self.body_patterns):
            return "body"
        folded_subject = subject_text.casefold()
        for keyword in self.subject_keywords:
            if keyword.casefold() in folded_subject:
                return "subject"
        folded_body = body_text.casefold()
        for keyword in self.body_keywords:
            if keyword.casefold() in folded_body:
                return "body"
        return None

    def matches(self, from_addr: str, subject: str, body: str) -> bool:
        return self.matched_reason(from_addr, subject, body) is not None


@dataclass(frozen=True)
class RedactionCategory:
    name: str
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class Rules:
    version: int
    noise: MatchRules
    privacy: MatchRules
    redaction: tuple[RedactionCategory, ...]
    url_param_pattern: re.Pattern[str]
    url_secret_category: str
    max_chars: int
    lead_chars: int
    tail_chars: int
    separator: str
    reply_prefixes: tuple[str, ...]
    storm_annotation: str

    def annotation(self, count: int) -> str:
        return self.storm_annotation.format(count=count)


def _patterns(values: Any, where: str) -> tuple[re.Pattern[str], ...]:
    if values is None:
        return ()
    if not isinstance(values, list):
        raise RuleLoadError(f"{where}: must be a list")
    compiled: list[re.Pattern[str]] = []
    for value in values:
        if not isinstance(value, str) or not value:
            raise RuleLoadError(f"{where}: non-string pattern")
        try:
            compiled.append(re.compile(value, re.IGNORECASE))
        except re.error as exc:
            raise RuleLoadError(f"{where}: invalid regex {value!r}: {exc}") from exc
    return tuple(compiled)


def _keywords(values: Any, where: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if not isinstance(values, list):
        raise RuleLoadError(f"{where}: must be a list")
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value:
            raise RuleLoadError(f"{where}: non-string keyword")
        result.append(value)
    return tuple(result)


def _match_rules(block: Any, where: str) -> MatchRules:
    if not isinstance(block, dict) or not block:
        raise RuleLoadError(f"{where}: must be a non-empty mapping")
    return MatchRules(
        sender=_patterns(block.get("sender_patterns"), f"{where}.sender_patterns"),
        domain=_patterns(block.get("domain_patterns"), f"{where}.domain_patterns"),
        subject_patterns=_patterns(
            block.get("subject_patterns"), f"{where}.subject_patterns"
        ),
        body_patterns=_patterns(block.get("body_patterns"), f"{where}.body_patterns"),
        subject_keywords=_keywords(block.get("subject_keywords"), f"{where}.subject_keywords"),
        body_keywords=_keywords(block.get("body_keywords"), f"{where}.body_keywords"),
    )


def parse_rules(document: Any) -> Rules:
    if not isinstance(document, dict):
        raise RuleLoadError("rules.yaml root must be a mapping")
    redaction = document.get("redaction") or {}
    categories_block = redaction.get("categories") if isinstance(redaction, dict) else None
    if not isinstance(categories_block, dict) or not categories_block:
        raise RuleLoadError("redaction.categories must be a non-empty mapping")
    categories: list[RedactionCategory] = []
    for name, block in categories_block.items():
        if not isinstance(name, str) or not isinstance(block, dict):
            raise RuleLoadError("redaction.categories entries must be mappings")
        categories.append(
            RedactionCategory(
                name=name,
                patterns=_patterns(block.get("patterns"), f"redaction.{name}.patterns"),
            )
        )
    url_pattern = redaction.get("url_param_pattern")
    if not isinstance(url_pattern, str):
        raise RuleLoadError("redaction.url_param_pattern must be a string")
    try:
        url_compiled = re.compile(url_pattern, re.IGNORECASE)
    except re.error as exc:
        raise RuleLoadError(f"redaction.url_param_pattern invalid: {exc}") from exc
    if "value" not in url_compiled.groupindex:
        raise RuleLoadError("redaction.url_param_pattern must define a named 'value' group")

    budget = document.get("budget") or {}
    folding = document.get("folding") or {}
    try:
        max_chars = int(budget["max_chars"])
        lead_chars = int(budget["lead_chars"])
        tail_chars = int(budget["tail_chars"])
        separator = str(budget["separator"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuleLoadError("budget.max_chars/lead_chars/tail_chars/separator required") from exc
    if not (0 < lead_chars <= max_chars and 0 < tail_chars < max_chars):
        raise RuleLoadError("budget lead/tail must be positive and below max_chars")
    if lead_chars + tail_chars > max_chars:
        raise RuleLoadError("budget lead_chars + tail_chars must not exceed max_chars")

    prefixes = folding.get("reply_prefixes") or ()
    annotation = folding.get("storm_annotation")
    if not isinstance(annotation, str) or "{count}" not in annotation:
        raise RuleLoadError("folding.storm_annotation must contain {count}")
    try:
        annotation.format(count=1)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise RuleLoadError("folding.storm_annotation must format with count") from exc

    return Rules(
        version=int(document.get("version", 1)),
        noise=_match_rules(document.get("noise"), "noise"),
        privacy=_match_rules(document.get("privacy"), "privacy"),
        redaction=tuple(categories),
        url_param_pattern=url_compiled,
        url_secret_category=str(redaction.get("url_secret_category", "SECRET")),
        max_chars=max_chars,
        lead_chars=lead_chars,
        tail_chars=tail_chars,
        separator=separator,
        reply_prefixes=tuple(p.casefold() for p in prefixes if isinstance(p, str)),
        storm_annotation=annotation,
    )


class RulesStore:
    """Loads rules.yaml and hot-reloads on mtime/size changes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._rules: Rules | None = None
        self._signature: tuple[int, int] | None = None

    def load(self, force: bool = False) -> Rules:
        try:
            stat = self.path.stat()
        except OSError as exc:
            raise RuleLoadError(f"cannot stat rules file {self.path}: {exc}") from exc
        signature = (stat.st_mtime_ns, stat.st_size)
        if not force and self._rules is not None and signature == self._signature:
            return self._rules
        try:
            document = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise RuleLoadError(f"cannot parse rules file {self.path}: {exc}") from exc
        rules = parse_rules(document)
        self._rules = rules
        self._signature = signature
        return rules

    @property
    def current(self) -> Rules:
        return self.load()


def classify_with_reason(
    rules: Rules, from_addr: str, subject: str, body: str
) -> tuple[str | None, str | None]:
    """Return ('noise'|'privacy'|None, match_reason). L2 is evaluated before L1."""
    privacy_reason = rules.privacy.matched_reason(from_addr, subject, body)
    if privacy_reason is not None:
        return "privacy", privacy_reason
    noise_reason = rules.noise.matched_reason(from_addr, subject, body)
    if noise_reason is not None:
        return "noise", noise_reason
    return None, None


def classify(rules: Rules, from_addr: str, subject: str, body: str) -> str | None:
    """Return 'noise', 'privacy' or None. L2 is evaluated before L1."""
    label, _reason = classify_with_reason(rules, from_addr, subject, body)
    return label
