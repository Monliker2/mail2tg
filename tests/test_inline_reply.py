"""Inline-reply router: pure helpers — tagging, extraction, and the security
rules that a manually pasted `mail2tg:<N>` must NOT be able to divert a reply.
No network, no aiogram runtime objects needed."""
from __future__ import annotations

from app.bot.inline_reply import clean_body, extract_tag, pick_record_id


def test_extract_tag_finds_first_match() -> None:
    assert extract_tag("\u200dmail2tg:43\nsome body") == 43
    assert extract_tag("bla bla mail2tg:7") == 7
    assert extract_tag("no marker here") is None
    assert extract_tag(None) is None
    assert extract_tag("") is None


def test_clean_body_strips_pasted_marker() -> None:
    assert clean_body("mail2tg:43 привет, как дела?") == "привет, как дела?"
    assert clean_body("  mail2tg:5  ") == ""
    assert clean_body(None) == ""
    assert clean_body("обычный текст") == "обычный текст"


# --- the security core -------------------------------------------------------

def test_tag_only_from_own_bot_quote() -> None:
    # A tag in the quoted message counts ONLY when it is our bot's message.
    assert (
        pick_record_id(quoted_text="\u200dmail2tg:12", quoted_is_own_bot=True) == 12
    )
    # User quoting THEIR OWN message with a crafted tag → ignored.
    assert (
        pick_record_id(quoted_text="\u200dmail2tg:999", quoted_is_own_bot=False) is None
    )
    # No quoted message at all → nothing.
    assert pick_record_id(quoted_text=None, quoted_is_own_bot=True) is None


def test_user_typed_tag_never_counts() -> None:
    # Even when quoting one of our mails, the record id must come from the
    # QUOTE, never from the user's reply text (pasted mail2tg:1 vs quote id 2).
    # Simulate: quote of our bot has id 2; user pastes mail2tg:1 in their text.
    # pick_record_id deliberately has no slot for user text → always quote-based.
    assert pick_record_id(quoted_text="\u200dmail2tg:2", quoted_is_own_bot=True) == 2
    # And no amount of pasting in the reply body can override it:
    body = clean_body("mail2tg:1 mail2tg:999 ответ")
    assert "mail2tg" not in body
    assert body == "ответ"
