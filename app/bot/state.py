"""FSM state definitions for the add-mailbox wizard."""
from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class AddMailbox(StatesGroup):
    host = State()
    port = State()
    ssl = State()
    login = State()
    password = State()
