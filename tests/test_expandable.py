from email.message import EmailMessage
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup

from app.mail.format import format_email
from app.mail.telegram import Block, Run, paginate
from app.main import _send_text_safe


def mail(html, plain=None):
    msg = EmailMessage()
    if plain:
        msg.set_content(plain)
        msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(html, subtype="html")
    raw = msg.as_bytes()
    result = format_email(raw)
    assert result.raw_eml == raw
    return result


def test_table_details():
    row = "<tr><td>сервер</td><td><details><summary>Пакеты</summary>один<br>один<br>два</details></td></tr>"
    result = mail("<table>" + row * 39 + "</table>", "plain")
    assert result.body.count("один") == 78
    assert result.body.count("сервер") == 39
    assert "plain" not in result.body
    markup = "".join(p.markup for p in paginate(result.blocks, 4000))
    assert markup.count("<blockquote expandable>Пакеты\nодин\nодин\nдва</blockquote>") == 39


def test_plain_preference_and_attachment():
    assert mail("<b>html</b>", "plain").body == "plain"
    m = EmailMessage()
    m.set_content("plain")
    m.add_attachment(b"<details>file</details>", maintype="text", subtype="html", filename="x.html")
    result = format_email(m.as_bytes())
    assert result.body == "plain" and len(result.attachments) == 1


def test_nested_and_untrusted():
    result = mail('''<details><summary>А &amp; Б 😁</summary>
        <ol><li>один<ul><li>два</li></ul></li></ol>
        <details><summary>Ещё</summary>&lt;b&gt;три&lt;/b&gt;</details>
        <script>bad</script><a href="javascript:bad">нет</a>
        <a href="https://example.org/?a=1&amp;b=2">да</a></details>''')
    page, = paginate(result.blocks, 4096)
    assert page.markup.count("<blockquote") == 1
    assert "1. один" in page and "• два" in page and "• Ещё" in page
    assert "&lt;b&gt;три&lt;/b&gt;" in page.markup
    assert "bad" not in page.markup
    assert 'href="https://example.org/?a=1&amp;b=2"' in page.markup


def test_long():
    items = [f"Строка {i} 😁 &amp; " + "x" * 25 for i in range(800)]
    result = mail("<details><summary>Список</summary>" + "<br>".join(items) + "</details>")
    pages = paginate(result.blocks, 5000)
    assert len(pages) > 8
    for p in pages:
        assert len(p.encode("utf-16-le")) <= 8192
        assert p.markup.startswith("<blockquote expandable>Список\n")
        assert p.markup.endswith("</blockquote>")
        assert BeautifulSoup(p.markup, "html.parser").get_text() == p
    assert [line for p in pages for line in p.splitlines()[1:]] == [x.replace("&amp;", "&") for x in items]


def test_links_and_code():
    pages = paginate([Block([Run("a" * 35), Run("ссылка", url="https://example.org"),
                             Run("😁" * 100, "pre")])], 40)
    assert sum(p.markup.count("<a ") for p in pages) == 1
    assert all(p.markup.count("<pre>") == p.markup.count("</pre>") for p in pages)
    assert "".join(pages) == "a" * 35 + "ссылка" + "😁" * 100


@pytest.mark.asyncio
async def test_fallback():
    page, = paginate(mail("<details><summary>Тест</summary>а<br>б &amp; в</details>").blocks, 100)
    bot = AsyncMock()
    bot.send_message.side_effect = [ValueError(), None, ValueError(), RuntimeError()]
    await _send_text_safe(bot, -1, page, "kb", message_thread_id=12)
    bot.send_message.assert_called_with(-1, "Тест\nа\nб & в", parse_mode=None,
                                        disable_web_page_preview=True, reply_markup="kb", message_thread_id=12)
    with pytest.raises(RuntimeError):
        await _send_text_safe(bot, -1, page)
