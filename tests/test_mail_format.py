from email.message import EmailMessage
from app.mail.format import format_email
from app.main import _tg_escape_html


def test_simple_email_formatted():
    msg = EmailMessage()
    msg["From"] = "Alice <alice@example.org>"
    msg["To"] = "recipient@example.org"
    msg["Subject"] = "Integration subject"
    msg["Message-ID"] = "<format-test@example.org>"
    msg.set_content("Hello Telegram!")
    result = format_email(msg.as_bytes())
    assert "Integration subject" in result.subject
    assert "Hello Telegram!" in result.body


def test_telegram_html_escapes_untrusted_input():
    result = _tg_escape_html('Hello <script>alert(1)</script> & [Docs](https://example.org?a=1&b=2)')
    assert "<script>" not in result
    assert "&lt;script&gt;" in result
    assert '<a href="https://example.org?a=1&amp;b=2">Docs</a>' in result
