"""FSM states for the mail2tg bot wizards.

Each state has a `stack: list[str]` in the FSM-context data so the bot
can walk steps backward (`wiz:back`) without re-asking.
"""
from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class AddMailbox(StatesGroup):
    provider = State()
    host = State()
    port = State()
    ssl = State()
    login = State()
    password = State()


class AddSmtp(StatesGroup):
    host = State()
    port = State()
    tls = State()
    login = State()
    password = State()


class EditImap(StatesGroup):
    """Reconfigure an EXISTING mailbox's incoming (IMAP) settings."""
    host = State()
    port = State()
    ssl = State()
    login = State()
    password = State()

