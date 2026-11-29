from __future__ import annotations

from pathlib import Path

import yaml

from mailbrief.redaction import Redactor, apply_budget, mask_privacy_subject
from mailbrief.rules_engine import RulesStore, classify

from tests.helpers import FIXTURES_DIR, load_fixture_rows

VPS_ROOT = FIXTURES_DIR.parents[1]
PHONE_1 = "13" + "80013" + "8000"
PHONE_2 = "15" + "90024" + "9000"
ID_CARD = "110101" + "19900307" + "123X"
BANK_CARD = "62" + "2202" + "1234" + "567890"
API_KEY = "sk-" + "live-" + "abcdefghijklmnop123456"
URL_TOKEN = "urltoken" + "0123456789abcdef"


def _rules():
    return RulesStore(VPS_ROOT / "rules.yaml").load()


def test_l1_l2_classification_uses_rules_yaml() -> None:
    rules = _rules()
    assert classify(rules, "deals@shopnow.example", "限时优惠 50% off", "") == "noise"
    assert classify(rules, "billing@bank.example", "您的信用卡账单", "") == "privacy"
    assert classify(rules, "alice@company.example", "Re: 项目排期讨论", "见附件") is None
    # Explicit L1-before-L2 ordering: a keyword in both sets stays noise.
    assert classify(rules, "deals@shopnow.example", "广告 账单", "") == "noise"


def test_l2_subject_masks_amounts_and_all_digits() -> None:
    masked = mask_privacy_subject(
        f"您的信用卡账单金额 12,345.67 元，卡号 {BANK_CARD}，12月5日前还款"
    )
    assert "12,345.67" not in masked
    assert BANK_CARD not in masked
    assert "[AMOUNT]" in masked
    assert "[CODE]" in masked
    assert not any(char.isdigit() for char in masked)


def test_l3_numbered_entities_stable_and_incrementing() -> None:
    rules = _rules()
    redactor = Redactor(rules)
    text = (
        f"call {PHONE_1} or {PHONE_1}; backup {PHONE_2}; "
        f"id {ID_CARD}; card {BANK_CARD}; key {API_KEY}; "
        f"https://staging.example/api?token={URL_TOKEN}"
    )
    output = redactor.redact(text)
    assert output.count("[PHONE_1]") == 2
    assert "[PHONE_2]" in output
    assert "[ID_1]" in output
    assert "[CARD_1]" in output
    assert "[SECRET_1]" in output
    assert "[SECRET_2]" in output
    assert "token=[SECRET_2]" in output
    for secret in (PHONE_1, PHONE_2, ID_CARD, BANK_CARD, API_KEY, URL_TOKEN):
        assert secret not in output
    # A different value in the same category increments, not reuses.
    assert "[PHONE_2]" not in redactor.redact(PHONE_1)


def test_l3_same_map_applies_to_subject_then_body() -> None:
    rules = _rules()
    redactor = Redactor(rules)
    subject = redactor.redact(f"Call {PHONE_1} now")
    body = redactor.redact(f"Again {PHONE_1}. Card {BANK_CARD}.")
    assert subject == "Call [PHONE_1] now"
    assert body == "Again [PHONE_1]. Card [CARD_1]."
    assert set(redactor.mapping()) == {
        ("PHONE", PHONE_1),
        ("CARD", BANK_CARD),
    }


def test_budget_is_exactly_lead_2500_plus_separator_plus_tail_500() -> None:
    separator = "\n\n[... 中间内容已截断 ...]\n\n"
    text = "L" * 2500 + "M" * 1000 + "R" * 500
    result = apply_budget(
        text, max_chars=3000, lead_chars=2500, tail_chars=500, separator=separator
    )
    assert result == text[:2500] + separator + text[-500:]
    assert len(result) == 2500 + len(separator) + 500
    assert result.startswith("L" * 2500)
    assert result.endswith("R" * 500)
    short = "S" * 3000
    assert apply_budget(
        short, max_chars=3000, lead_chars=2500, tail_chars=500, separator=separator
    ) == short


def test_rules_yaml_hot_reloads_without_restart(tmp_path: Path) -> None:
    document = yaml.safe_load((VPS_ROOT / "rules.yaml").read_text(encoding="utf-8"))
    rules_path = tmp_path / "rules.yaml"
    rules_path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    store = RulesStore(rules_path)
    before = store.load()
    assert classify(before, "friend@example.com", "限时优惠", "") == "noise"

    document["noise"]["subject_keywords"] = [
        keyword
        for keyword in document["noise"]["subject_keywords"]
        if keyword != "限时优惠"
    ]
    rules_path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    after = store.load()
    assert after is not before
    assert classify(after, "friend@example.com", "限时优惠", "") is None


def test_fixture_rows_feed_classification_without_bodies_to_llm() -> None:
    rules = _rules()
    rows = {row["id"]: row for row in load_fixture_rows()}
    bank = rows["fixture-09"]
    ad = rows["fixture-10"]
    normal = rows["fixture-06"]
    assert classify(rules, bank["from_addr"], bank["subject"], bank["body_text"]) == "privacy"
    assert classify(rules, ad["from_addr"], ad["subject"], ad["body_text"]) == "noise"
    assert classify(rules, normal["from_addr"], normal["subject"], normal["body_text"]) is None
