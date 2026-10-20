"""Billing tests: payload codec, wallet, webhook idempotency (pure DB logic)."""
from __future__ import annotations

import asyncio
import base64

from app.billing.payment import (
    apply_webhook,
    pack_payload,
    unpack_payload,
)
from app.billing.wallet import (
    credits_slots,
    grant_credits,
    revoke_credits,
    user_effective_limit,
)
from app.db.database import session_scope
from app.db.models import Payment, User


def test_payload_codec_roundtrip():
    raw = pack_payload(123, 4)
    assert unpack_payload(raw) == (123, 4)
    foreign = base64.urlsafe_b64encode(b"other:1:2:3").decode().rstrip("=")
    assert unpack_payload(foreign) is None
    assert unpack_payload("garbage!!") is None
    assert unpack_payload("") is None


def test_wallet_grant_revoke_and_limit(env):
    async def run():
        tg = 424242
        b1 = await grant_credits(tg, 500, reason="test")
        b2 = await grant_credits(tg, 500, reason="test")
        lim = await user_effective_limit(tg)
        b3 = await revoke_credits(tg, 100, reason="admin")
        over = await revoke_credits(tg, 10**9, reason="admin")
        return b1, b2, lim, b3, over

    b1, b2, lim, b3, over = asyncio.new_event_loop().run_until_complete(run())
    assert b1 == 500
    assert b2 == 1000
    # base = plan "free" (1 slot); 1000 credits = +10 slots
    assert lim == 11
    assert b3 == 900
    assert over == 0  # never negative
    assert credits_slots(99) == 0
    assert credits_slots(199) == 1


def test_webhook_confirms_exactly_once(env):
    async def run():
        tg = 9001
        async with session_scope() as s:
            s.add(
                Payment(
                    tg_id=tg,
                    plan_id=1,
                    txn_id="txn-once-1",
                    amount_cents=500,
                    status="pending",
                )
            )
        r1 = await apply_webhook("txn-once-1", "CONFIRMED", {"id": "txn-once-1"})
        bal1 = await grant_credits(tg, 0)
        r2 = await apply_webhook("txn-once-1", "CONFIRMED", {"id": "txn-once-1"})
        bal2 = await grant_credits(tg, 0)
        r3 = await apply_webhook("no-such-txn", "CONFIRMED", {})
        return r1, bal1, r2, bal2, r3

    r1, bal1, r2, bal2, r3 = asyncio.new_event_loop().run_until_complete(run())
    assert r1 == "granted"
    assert bal1 == 500
    assert r2 == "already"
    assert bal2 == 500  # no double credit
    assert r3 == "ignored"


def test_webhook_canceled_does_not_credit(env):
    async def run():
        tg = 9100
        async with session_scope() as s:
            s.add(
                Payment(
                    tg_id=tg,
                    plan_id=1,
                    txn_id="txn-cancel-1",
                    amount_cents=300,
                    status="pending",
                )
            )
        r = await apply_webhook("txn-cancel-1", "CANCELED", {})
        bal = await grant_credits(tg, 0)
        return r, bal

    r, bal = asyncio.new_event_loop().run_until_complete(run())
    assert r == "canceled"
    assert bal == 0


def test_unconfirmed_payment_gives_no_balance(env):
    async def run():
        tg = 9200
        async with session_scope() as s:
            s.add(
                Payment(
                    tg_id=tg,
                    plan_id=1,
                    txn_id="txn-pending-1",
                    amount_cents=999,
                    status="pending",
                )
            )
            s.add(User(tg_id=tg, per_user_max_mailboxes=2))
            return tg

    tg = asyncio.new_event_loop().run_until_complete(run())
    lim = asyncio.new_event_loop().run_until_complete(user_effective_limit(tg))
    assert lim == 2  # pending payment must not grant any slots (only the explicit per-user override applies)
