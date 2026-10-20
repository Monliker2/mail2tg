"""FSM state definitions for the bot wizards."""
from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class AddMailbox(StatesGroup):
    host = State()
    port = State()
    ssl = State()
    login = State()
    password = State()


class AddSmtp(StatesGroup):
    """Configure outgoing SMTP for an existing mailbox (/mailbox smtp <id>)."""

    host = State()
    port = State()
    tls = State()     # ssl | starttls | plain
    login = State()
    password = State()


class ReplyText(StatesGroup):
    """Collecting reply text for a delivered message (`/reply <id>`)."""

    text = State()
