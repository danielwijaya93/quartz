"""Unit tests for channel formatting, HTML stripping, quote stripping, and filename sanitization."""

from __future__ import annotations

from quartz.channels.format import sanitize_filename, strip_html, strip_quoted_reply


def test_strip_quoted_reply_preserves_forwarded_messages_markdown_quotes_and_python_repl() -> None:
    forwarded = (
        "FYI, please review this.\n\n"
        "---------- Forwarded message ---------\n"
        "From: Bob <bob@example.com>\n"
        "Date: Mon, Apr 1, 2026\n"
        "Subject: Budget\n\n"
        "Numbers look good."
    )
    assert strip_quoted_reply(forwarded) == forwarded

    markdown_quote = (
        "Here is the relevant section:\n\n"
        "> The spec says clients must track state strings per type."
    )
    assert strip_quoted_reply(markdown_quote) == markdown_quote

    python_repl = (
        "Run this check:\n\n"
        ">>> x = 40 + 2\n"
        ">>> x"
    )
    assert strip_quoted_reply(python_repl) == python_repl

    bare_hr = (
        "Part 1\n\n"
        "____________________\n\n"
        "Part 2"
    )
    assert strip_quoted_reply(bare_hr) == bare_hr

    fenced_separator = (
        "Example separator:\n\n"
        "```\n"
        "-----Original Message-----\n"
        "```\n\n"
        "Still part of the message."
    )
    assert strip_quoted_reply(fenced_separator) == fenced_separator


def test_strip_quoted_reply_handles_thunderbird_android_footer_and_wrapped_attribution() -> None:
    thunderbird = (
        "Looks good, ship it.\n\n"
        "On Tue, Apr 1, 2026 at 10:00 AM Alice <alice@example.com> wrote:\n"
        "> Ready to release?\n"
        "> Let me know.\n\n"
        "-- \n"
        "Sent from my Android device with Thunderbird."
    )
    assert strip_quoted_reply(thunderbird) == "Looks good, ship it."

    three_line_wrapped = (
        "Confirmed.\n\n"
        "On Wed, Apr 2, 2026 at 11:30 AM,\n"
        "Alice Smith <alice.smith@really-long-domain.example.com>\n"
        "wrote:\n"
        "> Please confirm receipt.\n"
        "> Thanks!"
    )
    assert strip_quoted_reply(three_line_wrapped) == "Confirmed."

    outlook = (
        "Approved.\n\n"
        "________________________________\n"
        "From: Alice <alice@example.com>\n"
        "Sent: Tuesday, April 1, 2026 9:00 AM\n"
        "To: Bot <bot@example.com>\n"
        "Subject: Re: Budget\n\n"
        "Old body"
    )
    assert strip_quoted_reply(outlook) == "Approved."

    mobile_footer_only = (
        "Thanks!\n\n"
        "On Thu, Apr 3, 2026 Alice wrote:\n"
        "> Old question\n\n"
        "Sent from my iPhone"
    )
    assert strip_quoted_reply(mobile_footer_only) == "Thanks!"

    # A standalone signature without a quoted attribution must be preserved.
    sig_no_quote = "Hello!\n\n> Quoted spec line\n\n-- \nDaniel"
    assert strip_quoted_reply(sig_no_quote) == sig_no_quote


def test_strip_html_preserves_block_boundaries_tables_and_handles_unclosed_script() -> None:
    html = (
        "<h1>Title</h1>"
        "<table><tr><th>K</th><th>V</th></tr>"
        "<tr><td>Alpha</td><td>42</td></tr></table>"
        "<blockquote>Quote line</blockquote>"
        "<pre>code line</pre>"
        "<script/>"
        "<p>After self-closing script</p>"
        "<style/>"
        "<p>After self-closing style</p>"
    )
    text = strip_html(html)
    assert "TitleK" not in text
    assert "Title\n\nK\n\nV\n\nAlpha\n\n42" in text
    assert "Quote line" in text
    assert "code line" in text
    assert "After self-closing script" in text
    assert "After self-closing style" in text

    unclosed = "<p>Visible text</p><script>alert('hidden')"
    assert strip_html(unclosed) == "Visible text"


def test_sanitize_filename_strips_control_chars_and_caps_utf8_bytes() -> None:
    assert sanitize_filename("foo\x00bar\rbaz\n.pdf") == "foobarbaz.pdf"
    assert sanitize_filename("\x00\x01\x1f\x7f") == "attachment"

    long_ascii = "x" * 300 + ".pdf"
    sanitized_ascii = sanitize_filename(long_ascii)
    assert len(sanitized_ascii.encode("utf-8")) == 255
    assert sanitized_ascii.endswith(".pdf")

    long_utf8 = "é" * 200 + ".pdf"
    sanitized_utf8 = sanitize_filename(long_utf8)
    assert len(sanitized_utf8.encode("utf-8")) <= 255
    assert sanitized_utf8.endswith(".pdf")
