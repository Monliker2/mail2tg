"""ORM models for mail2tg."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class User(Base):
    __tablename__ = "users"

    tg_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|banned
    plan_id: Mapped[int] = mapped_column(Integer, ForeignKey("plans.id"), default=1)
    per_user_max_mailboxes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Internal wallet (cents). 1 ₽ (100) = 1 extra mailbox slot.
    # Credited on payment (admin can also top up manually); never goes negative.
    credits_cents: Mapped[int] = mapped_column(Integer, default=0)
    # Fernet token; only decrypt on demand, never store plaintext.
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    mailboxes: Mapped[list[Mailbox]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User tg_id={self.tg_id} status={self.status}>"


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    max_mailboxes: Mapped[int] = mapped_column(Integer, default=1)
    approval_required: Mapped[bool] = mapped_column(Boolean, default=True)
    # --- monetization (admin-configurable in the web panel) ---
    # Payment link price (cents). 0 = plan is not sold through the bot.
    price_cents: Mapped[int] = mapped_column(Integer, default=0)
    # Wallet credit granted on successful payment (cents; 1 ₽ = 1 extra mailbox slot).
    grant_cents: Mapped[int] = mapped_column(Integer, default=0)
    smtp_replies: Mapped[bool] = mapped_column(Boolean, default=False)
    approval_bypass: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Plan {self.name} max={self.max_mailboxes}>"


class Mailbox(Base):
    __tablename__ = "mailboxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.tg_id"))
    name: Mapped[str] = mapped_column(String(120))
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=993)
    use_ssl: Mapped[bool] = mapped_column(Boolean, default=True)
    folder: Mapped[str] = mapped_column(String(120), default="INBOX")
    imap_user: Mapped[str] = mapped_column(String(255))
    # Fernet-encrypted IMAP password.
    pass_encrypted: Mapped[str] = mapped_column(Text)
    # --- optional SMTP (outgoing replies) — user adds on demand ---
    smtp_host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    smtp_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    smtp_starttls: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # True/False/None=off
    smtp_user: Mapped[str | None] = mapped_column(String(255), nullable=True)
    smtp_pass_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_from: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # pending | active | error | stopped
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_check: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Last delivered UID, to avoid re-delivering on (re)start.
    last_seen_uid: Mapped[int] = mapped_column(Integer, default=0)

    user: Mapped[User] = relationship(back_populates="mailboxes")
    routes: Mapped[list[Route]] = relationship(
        back_populates="mailbox", cascade="all, delete-orphan"
    )
    delivered: Mapped[list[Delivered]] = relationship(
        back_populates="mailbox", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Mailbox id={self.id} {self.name}@{self.host} {self.status}>"


class Route(Base):
    """Delivery target: a mailbox can fan out to N chats/groups/channels."""

    __tablename__ = "routes"
    __table_args__ = (UniqueConstraint("mailbox_id", "chat_id", name="uq_route_mb_chat"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(Integer, ForeignKey("mailboxes.id"))
    chat_id: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    mailbox: Mapped[Mailbox] = relationship(back_populates="routes")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Route mailbox={self.mailbox_id} chat={self.chat_id}>"


class Delivered(Base):
    """Dedup + delivery ledger keyed on (mailbox_id, message_id)."""

    __tablename__ = "delivered"
    __table_args__ = (UniqueConstraint("mailbox_id", "message_id", name="uq_delivered_mb_msg"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(Integer, ForeignKey("mailboxes.id"))
    message_id: Mapped[str] = mapped_column(String(512), default="")
    uid: Mapped[int] = mapped_column(Integer, default=0)
    chat_id: Mapped[int] = mapped_column(Integer, default=0)
    # delivered | skipped_oversize | failed
    status: Mapped[str] = mapped_column(String(24), default="delivered")
    subject: Mapped[str] = mapped_column(String(512), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    mailbox: Mapped[Mailbox] = relationship(back_populates="delivered")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Delivered mb={self.mailbox_id} msg={self.message_id[:24]} {self.status}>"


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class RateEvent(Base):
    __tablename__ = "rate_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(32), default="mailbox_add")
    ts: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )


class DeliveryRecord(Base):
    """A stored delivered email — powers /reply <id> and /source <id>.

    Kept separate from the dedup ledger so the ledger stays a tiny hot-path
    index and records can be GC'd independently (e.g. admin "purge").
    """

    __tablename__ = "delivery_records"
    __table_args__ = (
        UniqueConstraint("mailbox_id", "message_id", name="uq_delrec_mb_msg"),
        Index("ix_delrec_tg_created", "tg_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(Integer, ForeignKey("mailboxes.id"), index=True)
    tg_id: Mapped[int] = mapped_column(Integer, index=True)
    message_id: Mapped[str] = mapped_column(String(512), default="")
    uid: Mapped[int] = mapped_column(Integer, default=0)
    subject: Mapped[str] = mapped_column(String(512), default="")
    from_addr: Mapped[str] = mapped_column(String(512), default="")
    to_addr: Mapped[str] = mapped_column(String(512), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    chat_id: Mapped[int] = mapped_column(Integer, default=0)
    # sha256 of the raw .eml bytes when stored
    raw_hash: Mapped[str] = mapped_column(String(128), default="")
    raw_size: Mapped[int] = mapped_column(Integer, default=0)
    # filesystem path to the saved raw .eml (empty = not stored)
    eml_path: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class EventLog(Base):
    """Lightweight action audit (replies, admin ops). Human-readable."""

    __tablename__ = "event_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(Integer, index=True)
    mailbox_id: Mapped[int] = mapped_column(Integer, default=0)
    action: Mapped[str] = mapped_column(String(48))
    detail: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


class Payment(Base):
    """One Platega transaction attempt (idempotent by the external id)."""

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Platega transactionId (uuid) — UNIQUE: webhook retries must not double-credit.
    txn_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    tg_id: Mapped[int] = mapped_column(Integer, index=True)
    plan_id: Mapped[int] = mapped_column(Integer, ForeignKey("plans.id"))
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    # pending | confirmed | canceled | chargedback
    status: Mapped[str] = mapped_column(String(16), default="pending")
    raw: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class Subscription(Base):
    """Billing placeholder (future plans/payments)."""

    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(Integer, index=True)
    plan_id: Mapped[int] = mapped_column(Integer, ForeignKey("plans.id"))
    activated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
