"""Pre-LLM storm folding for non-reply subjects (PRD §3.2 F2.3).

Replies (`Re:` / `回复:`) are never collapsed: each incremental message in a
human thread is summarized independently. Alert storms with the same
(from_addr, normalized subject) collapse to the newest message; the others
reuse its summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence

from .rules_engine import Rules


class FoldItem(Protocol):
    from_addr: str
    subject: str | None
    received_at: int


@dataclass
class StormPlan:
    representatives: list[int] = field(default_factory=list)
    group_members: dict[int, list[int]] = field(default_factory=dict)
    folded: dict[int, int] = field(default_factory=dict)
    group_sizes: dict[int, int] = field(default_factory=dict)

    def size_for(self, representative: int) -> int:
        return self.group_sizes.get(representative, 1)


def _ws(value: str | None) -> str:
    return " ".join((value or "").split())


def is_reply(subject: str | None, rules: Rules) -> bool:
    text = _ws(subject)
    folded = text.casefold()
    return any(folded.startswith(prefix) for prefix in rules.reply_prefixes)


def normalize_subject(subject: str | None, rules: Rules | None = None) -> str:
    text = _ws(subject)
    prefixes = rules.reply_prefixes if rules is not None else ("re:", "回复:", "回复：")
    changed = True
    while changed:
        changed = False
        folded = text.casefold()
        for prefix in prefixes:
            if folded.startswith(prefix):
                text = text[len(prefix) :].lstrip()
                changed = True
                break
    return _ws(text).casefold()


def plan_storm(items: Sequence[FoldItem], rules: Rules) -> StormPlan:
    groups: dict[tuple[str, str], list[int]] = {}
    reply_indices: list[int] = []
    for index, item in enumerate(items):
        if is_reply(item.subject, rules):
            reply_indices.append(index)
            continue
        key = ((item.from_addr or "").strip().casefold(), normalize_subject(item.subject, rules))
        groups.setdefault(key, []).append(index)

    plan = StormPlan()
    for indices in groups.values():
        if len(indices) > 1:
            newest = max(indices, key=lambda i: (items[i].received_at, i))
            plan.representatives.append(newest)
            plan.group_members[newest] = sorted(indices, key=lambda i: items[i].received_at)
            plan.group_sizes[newest] = len(indices)
            for index in indices:
                if index != newest:
                    plan.folded[index] = newest
        else:
            index = indices[0]
            plan.representatives.append(index)
            plan.group_members[index] = [index]
            plan.group_sizes[index] = 1

    for index in reply_indices:
        plan.representatives.append(index)
        plan.group_members[index] = [index]
        plan.group_sizes[index] = 1

    plan.representatives.sort()
    return plan
