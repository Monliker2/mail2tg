"""Gates tests: quota + rate-limit (pure DB logic)."""
from __future__ import annotations

import asyncio

from app import gates
from app.crypto import encrypt_secret
from app.db.database import session_scope
from app.db.models import Mailbox, User


def test_user_quota_blocks_third(env):
    # env sets PER_USER_MAX_MAILBOXES=2
    async def run():
        tg = 7777
        async with session_scope() as s:
            s.add(User(tg_id=tg, per_user_max_mailboxes=2))
            for i in range(2):
                s.add(Mailbox(
                    user_id=tg, name=f"m{i}", host="h", port=993,
                    use_ssl=True, folder="INBOX", imap_user="u@example.com",
                    pass_encrypted=encrypt_secret("x"), status="active",
                ))
            g1 = await gates.can_add_mailbox(s, tg)
            # add a third -> should fail
            s.add(Mailbox(
                user_id=tg, name="m3", host="h", port=993, use_ssl=True,
                folder="INBOX", imap_user="u@example.com",
                pass_encrypted=encrypt_secret("x"), status="active",
            ))
            g2 = await gates.can_add_mailbox(s, tg)
            return g1, g2

    g1, _g2 = asyncio.new_event_loop().run_until_complete(run())
    # After 2 active, we are at the limit -> first extra call is blocked.
    assert g1.ok is False
