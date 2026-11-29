from __future__ import annotations

from dataclasses import dataclass

from mailbrief.folding import is_reply, normalize_subject, plan_storm
from mailbrief.rules_engine import RulesStore

from tests.helpers import FIXTURES_DIR


def _rules():
    return RulesStore(FIXTURES_DIR.parents[1] / "rules.yaml").load()


@dataclass
class Item:
    from_addr: str
    subject: str
    received_at: int


def test_five_mail_non_re_storm_folds_to_newest() -> None:
    rules = _rules()
    items = [
        Item("alerts@monitoring.example", "[ALERT] Disk usage 92%", 100 + index)
        for index in range(5)
    ]
    plan = plan_storm(items, rules)
    assert plan.representatives == [4]
    assert plan.group_sizes[4] == 5
    assert sorted(plan.folded) == [0, 1, 2, 3]
    assert all(rep == 4 for rep in plan.folded.values())
    assert rules.annotation(plan.size_for(4)) == "（同主题共 5 封）"


def test_three_mail_re_thread_never_folds() -> None:
    rules = _rules()
    items = [
        Item("alice@company.example", "Re: 项目排期讨论", 100 + index)
        for index in range(3)
    ]
    plan = plan_storm(items, rules)
    assert plan.representatives == [0, 1, 2]
    assert plan.folded == {}
    assert all(plan.size_for(index) == 1 for index in range(3))
    assert all(is_reply(item.subject, rules) for item in items)


def test_normalization_groups_whitespace_and_case_but_not_senders() -> None:
    rules = _rules()
    items = [
        Item("Alerts@Monitoring.Example", "  [ALERT]   Disk usage  ", 1),
        Item("alerts@monitoring.example", "[alert] disk USAGE", 2),
        Item("other@monitoring.example", "[ALERT] Disk usage", 3),
    ]
    plan = plan_storm(items, rules)
    assert plan.representatives == [1, 2]
    assert plan.group_sizes[1] == 2
    assert plan.folded == {0: 1}
    assert normalize_subject(" Re:  Foo   Bar ") == "foo bar"
