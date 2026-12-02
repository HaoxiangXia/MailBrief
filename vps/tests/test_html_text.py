from __future__ import annotations

from mailbrief.html_text import html_to_text, normalize_text, plain_text, strip_quoted_history


def test_html_extraction_drops_scripts_hrefs_and_collapses_blanks() -> None:
    html = """
    <html><head><style>body{color:red}</style><script>alert('x')</script></head>
    <body><div>Hello,</div><div>&nbsp;</div><div>&nbsp;</div>
    <div>New dashboard is live.</div>
    <p><a href="https://track.example.com/c?token=TRACKING_SECRET_123">View update</a></p>
    </body></html>
    """
    text = html_to_text(html)
    assert "alert" not in text
    assert "color:red" not in text
    assert "TRACKING_SECRET_123" not in text
    assert "https://track.example.com" not in text
    assert "View update" in text
    assert "Hello," in text
    assert "New dashboard is live." in text
    assert "Hello,\n\nNew dashboard" in text


def test_blank_line_collapse() -> None:
    assert normalize_text("a\n\n\n\nb\n\n\n") == "a\n\nb"
    assert normalize_text("  a  \n  b  ") == "a\nb"


def test_removed_nodes_preserve_text_after_closing_tags() -> None:
    assert html_to_text(
        "<div><style>p { color: red }</style>Starts here"
        "<b> in bold</b><script>hidden()</script> and continues.</div>"
    ) == "Starts here in bold and continues."


def test_quoted_history_markers_are_removed() -> None:
    cases = [
        ("Visible conclusion\n\n-----Original Message-----\nOLD_SECRET_A", "Visible conclusion"),
        ("Visible conclusion\n\nOn Tue, Nov 25, 2026 at 9:00 AM, Bob wrote:\nOLD_SECRET_B", "Visible conclusion"),
        ("Visible conclusion\n\n在 2026年11月24日 9:00，Bob 写道：\nOLD_SECRET_C", "Visible conclusion"),
        ("Visible conclusion\n\n发件人: Bob\n发送时间: 昨天\nOLD_SECRET_D", "Visible conclusion"),
        ("Visible conclusion\n> OLD_SECRET_E\n> more", "Visible conclusion"),
    ]
    for raw, expected in cases:
        text = strip_quoted_history(normalize_text(raw))
        assert text == expected
        assert "OLD_SECRET" not in text


def test_ordinary_sentence_starting_with_on_is_kept() -> None:
    text = plain_text("On Monday we reviewed the plan.\n\nNext steps follow.")
    assert text.startswith("On Monday we reviewed the plan.")
    assert "Next steps follow." in text
