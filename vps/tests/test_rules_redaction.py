from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mailbrief.redaction import Redactor, apply_budget, mask_privacy_subject
from mailbrief.rules_engine import RuleLoadError, RulesStore, classify, parse_rules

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
    assert classify(rules, "deals@shopnow.example", "广告 账单", "点击退订") == "privacy"
    assert classify(rules, "sender@example.com", "Account notice", "OTP 123456\n点击退订") == "privacy"


def test_unsubscribe_footer_does_not_filter_an_ordinary_notification() -> None:
    rules = _rules()
    assert classify(rules, "sender@example.com", "Status update", "Manage preferences or unsubscribe") is None
    assert classify(rules, "sender@example.com", "Unsubscribe", "") == "noise"


def test_l2_account_takeover_subject_terms_classify_privacy() -> None:
    rules = _rules()
    for subject in (
        "Your verification code",
        "New security code",
        "Your passcode changed",
        "One-time sign-in link",
        "Reset password requested",
        "Your magic link",
        "Your login link",
        "您的验证码",
        "通知：动态码",
        "校验码 1234",
        "安全码已更新",
        "重置密码",
        "登录链接",
    ):
        assert classify(rules, "no-reply@accounts.example", subject, "") == "privacy", subject


def test_l2_account_takeover_body_terms_and_otp_boundary() -> None:
    rules = _rules()
    for body in (
        "Your one-time password is 123456",
        "The otp expires in 5 minutes",
        "Enter the verification code shown",
        "请使用动态码登录",
    ):
        assert classify(rules, "no-reply@accounts.example", "Account notice", body) == "privacy", body
    # `\botp\b` must not fire on embedded substrings.
    assert classify(rules, "alice@company.example", "Photos from the trip", "") is None
    assert classify(rules, "alice@company.example", "Hotpot dinner", "") is None
    assert classify(rules, "alice@company.example", "Trip", "The photos are attached") is None


def test_l2_bare_code_is_never_a_keyword() -> None:
    rules = _rules()
    assert classify(rules, "alice@company.example", "Code review notes", "") is None
    assert classify(rules, "alice@company.example", "Weekly sync", "Please review the code.") is None


def test_l2_subject_masks_amounts_and_four_to_eight_digit_codes() -> None:
    masked = mask_privacy_subject("您的信用卡账单 12,345.67 元，验证码 123456")
    assert masked == "您的信用卡账单 [AMOUNT]，验证码 [CODE]"


def test_l2_subject_keeps_years_short_digits_and_long_numbers() -> None:
    assert mask_privacy_subject("2026年11月账单") == "[CODE]年11月账单"
    assert mask_privacy_subject("Q4 2FA upgrade, v2.3") == "Q4 2FA upgrade, v2.3"
    assert mask_privacy_subject("您的验证码 123456") == "您的验证码 [CODE]"
    assert mask_privacy_subject("code " + "12345678") == "code [CODE]"
    # 9+ digit runs are phone/card/account numbers, not 4-8 digit codes.
    assert mask_privacy_subject("卡号 " + BANK_CARD) == "卡号 " + BANK_CARD
    assert mask_privacy_subject("ref " + "123456789") == "ref " + "123456789"


def test_invalid_subject_pattern_raises_rule_load_error(tmp_path: Path) -> None:
    document = yaml.safe_load((VPS_ROOT / "rules.yaml").read_text(encoding="utf-8"))
    document["privacy"]["subject_patterns"] = ["(unclosed"]
    rules_path = tmp_path / "rules.yaml"
    rules_path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    with pytest.raises(RuleLoadError, match="subject_patterns"):
        RulesStore(rules_path).load()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("noise",), {}),
        (("privacy",), []),
        (("noise", "body_keywords"), "unsubscribe"),
        (("privacy", "sender_patterns"), ""),
        (("redaction", "url_param_pattern"), "(?P<other>value)"),
        (("folding", "storm_annotation"), "{count} {unknown}"),
    ],
)
def test_misconfigured_rules_fail_at_load(path, value) -> None:
    document = yaml.safe_load((VPS_ROOT / "rules.yaml").read_text(encoding="utf-8"))
    block = document
    for key in path[:-1]:
        block = block[key]
    block[path[-1]] = value
    with pytest.raises(RuleLoadError, match=path[-1]):
        parse_rules(document)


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


def test_classify_with_reason_reports_four_noise_categories() -> None:
    from mailbrief.rules_engine import classify_with_reason

    rules = _rules()
    assert classify_with_reason(rules, "deals@shop.example", "Hi", "") == ("noise", "sender")
    assert classify_with_reason(rules, "hi@mailchimp.com", "Hi", "") == ("noise", "domain")
    assert classify_with_reason(rules, "friend@example.com", "限时优惠", "") == ("noise", "subject")
    assert classify_with_reason(rules, "friend@example.com", "Hi", "点击退订") == ("noise", "body")
