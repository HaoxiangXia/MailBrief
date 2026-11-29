from __future__ import annotations

import email

from mailbrief.headers import decode_from_name, decode_header_value

from tests.helpers import FIXTURES_DIR


def test_rfc2047_chinese_and_emoji_encoded_words() -> None:
    value = "=?UTF-8?B?5Lit5paH5Li76aKY?= =?UTF-8?B?8J+OiQ==?="
    assert decode_header_value(value) == "中文主题🎉"


def test_folded_encoded_words_from_eml_join_without_fake_spaces() -> None:
    message = email.message_from_bytes(
        (FIXTURES_DIR / "rescued_rfc2047.eml").read_bytes()
    )
    assert decode_header_value(message["Subject"]) == "中文主题"
    assert decode_from_name("=?UTF-8?B?5p2O6Zu3?=", "li@forum.example") == "李雷"


def test_mixed_charset_encoded_words_and_plain_prefix() -> None:
    assert decode_header_value("=?utf-8?B?5Lit5paH?= =?iso-8859-1?Q?caf=E9?=") == "中文café"
    assert decode_header_value("Re: =?utf-8?B?5Lit5paH?= =?utf-8?B?5Li76aKY?=") == "Re: 中文主题"


def test_raw_quoted_printable_rescued_header() -> None:
    message = email.message_from_bytes((FIXTURES_DIR / "rescued_qp.eml").read_bytes())
    assert decode_header_value(message["Subject"]) == "中文主题"


def test_raw_base64_rescued_header() -> None:
    message = email.message_from_bytes(
        (FIXTURES_DIR / "rescued_base64.eml").read_bytes()
    )
    assert decode_header_value(message["Subject"]) == "中文主题"


def test_unknown_charset_and_hostile_values_do_not_raise() -> None:
    assert decode_header_value("=?x-bogus?B?SGVsbG8=?=") == "Hello"
    assert decode_header_value("=?UTF-8?B?bad") == "=?UTF-8?B?bad"
    assert decode_header_value(None) == ""
    assert decode_header_value("line one\r\n\tline two") == "line one line two"


def test_from_name_falls_back_to_address() -> None:
    assert decode_from_name("", "alice@example.com") == "alice@example.com"
    assert decode_from_name(None, None) == ""
