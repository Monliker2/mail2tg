"""Payment lifecycle: link creation, webhook activation, user self-service.

Flow:
  user picks a priced plan
    → create_payment(plan, tg_id)   (persist row pending + pack payload)
    → bot sends Platega URL + «Я оплатил» fallback button
  Platega webhook (X-Secret-verified)
    → apply_webhook(...)             (idempotent: txn_id PK; status transitions)
  «Я оплатил» button
    → check_status(tg_id, txn_id)   (API status → apply_webhook)

Idempotency: Payment.txn_id is UNIQUE and the row is created BEFORE the
payment link exists, so repeated webhooks / status polls converge on the
same row and never double-credit. Crediting happens exactly once on the
pending → confirmed transition (rechecked under the transaction).
"""
from __future__ import annotations

import base64
import json
import logging
import secrets

from sqlalchemy import select

from app.billing import platega
from app.billing.wallet import grant_credits
from app.config import get_settings
from app.db.database import get_session_factory
from app.db.models import Payment, Plan, User

log = logging.getLogger(__name__)


class BillingError(Exception):
    """User-facing billing errors (safe to show in the bot)."""


# ---------------------------------------------------------------------------
# payload codec  — pack (tg_id, plan_id) into the Platega `payload` field
# ---------------------------------------------------------------------------

def pack_payload(tg_id: int, plan_id: int) -> str:
    raw = f"m2tg:{tg_id}:{plan_id}:{secrets.token_hex(6)}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unpack_payload(payload: str) -> tuple[int, int] | None:
    if not payload:
        return None
    try:
        pad = "=" * (-len(payload) % 4)
        raw = base64.urlsafe_b64decode((payload + pad).encode())
        prefix, tg, plan, _nonce = raw.decode().split(":")
        if prefix != "m2tg":
            return None
        return int(tg), int(plan)
    except Exception:  # noqa: BLE001 — foreign payload → not our payment
        return None


# ---------------------------------------------------------------------------
# link creation
# ---------------------------------------------------------------------------

async def get_sellable_plans() -> list[Plan]:
    async with get_session_factory()() as s:
        rows = (
            await s.execute(
                select(Plan).where(Plan.price_cents > 0).order_by(Plan.price_cents)
            )
        ).scalars().all()
    return [plan for plan in rows if await _plan_sellable(plan)]


async def _plan_sellable(plan: Plan) -> bool:
    s = get_settings()
    return bool(s.WALLET_ENABLED and platega.enabled())


async def create_payment(plan_id: int, tg_id: int) -> Payment:
    """Create a pending payment row + call Platega; returns the Payment (with txn/url)."""
    s = get_settings()
    if not platega.enabled():
        raise BillingError("оплата временно отключена администратором")
    public = s.PUBLIC_BASE_URL.rstrip("/")
    if not public:
        raise BillingError(
            "публичный URL бота не настроен (PUBLIC_BASE_URL в .env) — без него оплата не включится"
        )
    if tg_id in s.admin_tg_id_set:
        raise BillingError("админу платить нечем — зацени /admin 😉")

    async with get_session_factory()() as session:
        plan = await session.get(Plan, plan_id)
        if plan is None or plan.price_cents <= 0:
            raise BillingError("тут нечего покупать (план без цены)")
        user = await session.get(User, tg_id)
        if user is None:
            raise BillingError("начала нажми /start")
        if user.status != "active":
            raise BillingError("аккаунт заблокирован")
        payload = pack_payload(tg_id, plan.id)
        pay = Payment(
            tg_id=tg_id,
            plan_id=plan.id,
            amount_cents=int(plan.price_cents),
            status="pending",
        )
        # Placeholder id (UNIQUE constraint); replaced with the real one below.
        from uuid import uuid4

        pay.txn_id = "local-" + uuid4().hex[:16]
        session.add(pay)
        await session.commit()
        await session.refresh(pay)
        local_id = pay.id
        plan_name = plan.name
        amount = int(plan.price_cents)

    link = await _platega_create(
        amount_cents=amount,
        description=f"mail2tg: план «{plan_name}»",
        payload=payload,
        return_url=public + "/pay/success",
    )
    txn_id, url = link["transactionId"], link["url"]

    async with get_session_factory()() as session:
        row = await session.get(Payment, local_id)
        row.txn_id = txn_id
        row.raw = json.dumps({"create": link, "url": url}, ensure_ascii=True)[:2000]
        await session.commit()
        await session.refresh(row)
    return row


# ---------------------------------------------------------------------------
# webhook / status → activation
# ---------------------------------------------------------------------------

CONFIRMED = "confirmed"
CANCELED = "canceled"
CHARGEBACKED = "chargedback"


async def apply_webhook(txn_id: str, status: str, raw: dict) -> str:
    """Apply a Platega status to the matching payment row (idempotent).

    Returns one of: 'ignored', 'already', 'created', 'canceled', 'chargedback',
    'granted'. Never raises on already-settled rows.
    """
    st = (status or "").strip().upper()
    mapping = {
        "CONFIRMED": CONFIRMED,
        "PAID": CONFIRMED,
        "SUCCEED": CONFIRMED,
        "CANCELED": CANCELED,
        "CANCELLED": CANCELED,
        "CHARGEBACKED": CHARGEBACKED,
    }
    new_status = mapping.get(st)
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(Payment).where(Payment.txn_id == txn_id).limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            log.warning("webhook for unknown txn %s", txn_id)
            return "ignored"
        prev = row.status
        if new_status is None:
            # Informational (PENDING etc.): just log + refresh raw
            row.raw = _merge_raw(row.raw, raw)
            await session.commit()
            return "ignored"
        if prev == new_status:
            await session.commit()
            return "already"
        row.status = new_status
        row.raw = _merge_raw(row.raw, raw)
        await session.commit()
        grant = new_status == CONFIRMED
        tg_id = row.tg_id
        cents = row.amount_cents

    if grant:
        new_balance = await grant_credits(tg_id, cents, reason="platega")
        log.info("wallet grant +=%s → +%s balance=%s (txn=%s)", cents, cents, new_balance, txn_id)
        return "granted"
    if new_status == CANCELED:
        return "canceled"
    if new_status == CHARGEBACKED:
        return "chargedback"
    return "ignored"


def _merge_raw(old: str, new: dict) -> str:
    try:
        d = json.loads(old or "{}")
    except Exception:  # noqa: BLE001
        d = {}
    d["last"] = {**d.get("last", {}), **{k: new.get(k) for k in ("id", "status", "amount") if new.get(k) is not None}}
    return json.dumps(d, ensure_ascii=True)[:2000]


async def lookup_txn(tg_id: int, txn_id: str) -> Payment | None:
    async with get_session_factory()() as s:
        return (
            await s.execute(
                select(Payment)
                .where(Payment.txn_id == txn_id, Payment.tg_id == tg_id)
                .order_by(Payment.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


# ---------------------------------------------------------------------------
# Platega create (isolated so tests can monkeypatch this one seam)
# ---------------------------------------------------------------------------

async def _platega_create(
    *, amount_cents: int, description: str, payload: str, return_url: str
) -> dict:
    import asyncio

    def _run() -> dict:
        return platega.create_payment_link(
            amount_cents=amount_cents,
            description=description,
            payload=payload,
            return_url=return_url,
        )

    return await asyncio.get_running_loop().run_in_executor(None, _run)


async def verify_and_check_status(tg_id: int, txn_id: str) -> tuple[str, str]:
    """Fallback path: user taps «Я оплатил». Fetch status from Platega and apply.

    Returns (final_status, human_note).
    """
    if not platega.enabled():
        return "error", "оплата отключена"
    pay = await lookup_txn(tg_id, txn_id)
    if pay is None or pay.txn_id != txn_id:
        return "error", "платёж не найден (это не твой?)"
    import asyncio

    try:
        data = await asyncio.get_running_loop().run_in_executor(
            None, lambda: platega.get_transaction_status(txn_id)
        )
    except Exception as e:  # noqa: BLE001
        log.warning("status poll failed for %s: %s", txn_id, e)
        return pay.status, f"статус: {pay.status} (запрос не прошёл, попробуй чутка позже)"

    status = (data.get("status") or "").upper()
    result = await apply_webhook(pay.txn_id, status, data or {})
    return pay.status, _note_for(pay.status, result)


def _note_for(status: str, result: str) -> str:
    return {
        "confirmed": "✅ Оплачено! Баланс пополнен.",
        "pending": "⏳ Пока не вижу оплату — Platega ещё не подтвердил. Жди минуту и нажми ещё раз.",
        "canceled": "❌ Платёж отменён.",
        "chargedback": "❌ Платёж отозван банком (chargeback).",
        "error": "❌ Ошибка статус-проверки.",
    }.get(status, f"статус: {status}")
