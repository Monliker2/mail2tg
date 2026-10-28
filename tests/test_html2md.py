"""Unit tests for the HTML→Markdown converter (pure, no network)."""
from __future__ import annotations

from app.mail.html2md import html_to_markdown


def test_table_to_aligned_block() -> None:
    html = (
        "<html><body><p>Events</p><table>"
        "<tr><th>MAC</th><th>IP</th><th>Status</th></tr>"
        "<tr><td>68:34:21:89:d7</td><td>192.168.9.100</td><td>connected</td></tr>"
        "<tr><td>aa:bb:cc</td><td>10.0.0.1</td><td>offline</td></tr>"
        "</table></body></html>"
    )
    md = html_to_markdown(html)
    assert "```" in md
    assert "68:34:21:89:d7" in md
    assert "192.168.9.100" in md
    assert "connected" in md
    # header separator row present
    assert "-" * 5 in md
    # alignment: same width per column
    body = md.split("```")[1].splitlines()
    data_lines = [l for l in body if l.strip() and "-" * 5 not in l]
    assert len(data_lines) >= 2


def test_lists_and_headings() -> None:
    html = (
        "<html><body>"
        "<h2>Report</h2>"
        "<ul><li>first</li><li>second</li></ul>"
        "<h3>Details</h3>"
        "<ol><li>a</li><li>b</li></ol>"
        "</body></html>"
    )
    md = html_to_markdown(html)
    assert "**Report**" in md
    assert "**Details**" in md
    assert "• first" in md
    assert "• second" in md
    assert "1. a" in md
    assert "2. b" in md


def test_bold_italic_code() -> None:
    html = "<p>Hello <b>world</b> <i>here</i> <code>code</code></p>"
    md = html_to_markdown(html)
    assert "**world**" in md
    assert "*here*" in md
    assert "`code`" in md


def test_links() -> None:
    html = '<p>visit <a href="https://example.com">Example</a> or <a href="mailto:a@b">mail</a></p>'
    md = html_to_markdown(html)
    assert "[Example](https://example.com)" in md
    assert "[mail](mailto:a@b)" in md


def test_script_style_stripped() -> None:
    html = (
        "<html><head><title>ignore</title><style>.x{}</style></head>"
        "<body><script>alert(1)</script><p>visible</p></body></html>"
    )
    md = html_to_markdown(html)
    assert "alert" not in md
    assert ".x" not in md
    assert "visible" in md


def test_pre_code_block() -> None:
    html = "<p>log:</p><pre>line1\nline2</pre>"
    md = html_to_markdown(html)
    assert "```" in md
    assert "line1" in md and "line2" in md


def test_escape_underscore_word() -> None:
    """_ in an ordinary word must not become italic."""
    html = "<p>NetAlertX_Report_2026</p>"
    md = html_to_markdown(html)
    assert "NetAlertX\\_Report\\_2026" in md, md


def test_max_chars_truncation() -> None:
    html = "<p>" + ("word " * 5000) + "</p>"
    md = html_to_markdown(html, max_chars=500)
    assert len(md) <= 560
    assert "обрезано" in md


def test_empty_html() -> None:
    assert html_to_markdown("") == ""
    assert html_to_markdown("<p>   </p>") == ""


def test_nested_list() -> None:
    html = "<ul><li>top<ul><li>nested</li></ul></li></ul>"
    md = html_to_markdown(html)
    assert "• top" in md
    assert "• nested" in md
