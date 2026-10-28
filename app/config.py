"""Application configuration via pydantic-settings.

All runtime knobs come from env / .env. Secrets (BOT_TOKEN, ADMIN_*,
ENCRYPTION_KEY) are required for a working deployment.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- Telegram ---
    BOT_TOKEN: str = Field(default="", description="Bot token from BotFather")
    ADMIN_TG_IDS: str = Field(
        default="", description="Comma-separated TG ids allowed as web admins"
    )

    # --- Web admin ---
    ADMIN_USER: str = "admin"
    ADMIN_PASSWORD: str = "change-me"
    ADMIN_COOKIE_SECRET: str = "secret"

    # --- Limits (public bot defaults) ---
    GLOBAL_MAX_MAILBOXES: int = 100
    PER_USER_MAX_MAILBOXES: int = 1
    APPROVAL_REQUIRED: bool = True
    RATE_ADD_PER_HOUR: int = 10
    RATE_ADD_BURST: int = 5

    # --- Security ---
    ENCRYPTION_KEY: str = ""
    # /healthz bind access control. The app binds HOST (default 0.0.0.0 so
    # the admin UI is reachable), but the /healthz diagnostic is additionally
    # restricted to these client IPs (comma list, bare host or CIDR; ``*``
    # opens it publicly — not recommended). Defaults to loopback = off-limits
    # externally.
    HEALTHZ_ALLOWED_IPS: str = "127.0.0.1,::1"
    # Admin web login brute-force lockout (per remote IP).
    LOGIN_MAX_ATTEMPTS: int = 10
    LOGIN_LOCK_SECONDS: int = 900
    # SSRF guard: restrict the IMAP/SMTP hosts a user may configure to this
    # allowlist (comma-separated hostnames or CIDR). Empty = allow all
    # outbound (safe for a single-operator deployment). When set, only hosts
    # whose name (or resolved address) is allowed pass the pre-connect check.
    MAIL_HOST_ALLOWLIST: str = ""

    # --- Delivery ---
    ATTACHMENT_MAX_BYTES: int = 52_428_800  # 50 MB
    MESSAGE_CHUNK_CHARS: int = 4000
    IDLE_TIMEOUT_SECONDS: int = 2880
    POLL_INTERVAL_SECONDS: int = 60
    # Retention: last N delivered messages per user kept for /source <id>.
    DELIVERY_RECORDS_PER_USER: int = 200
    # --- Raw-mail RAM cache (replaces on-disk .eml; "RAM over disk") ---
    # Cap on the in-memory LRU of raw delivered bytes so /source stays usable
    # for recent mail without any plaintext on the volume. Small on purpose.
    RAW_CACHE_MAX_BYTES: int = 64 * 1024 * 1024   # 64 MiB
    RAW_CACHE_MAX_ITEMS: int = 256
    # --- OOM guard: hard cap on a single raw mail the worker will ever load ---
    # Bodies larger than this are rejected (skipped_oversize + notice) before
    # any of their bytes enter memory.  Set to the agreed 500 MB ceiling.
    # In practice the effective load cap is min(this, ATTACHMENT_MAX_BYTES),
    # because anything above the attachment limit is rejected downstream anyway.
    MAX_MAIL_BYTE_CAP: int = 500 * 1024 * 1024
    # Per cycle: max raw mail bytes one worker may read from IMAP before it
    # stops for the cycle.  A backlog can't pile N bodies into RAM at once;
    # the remainder waits for the next cycle.  Set >= MAX_MAIL_BYTE_CAP so a
    # single in-cap message always fits; the effective bound on what actually
    # gets loaded is the Telegram attachment limit.
    MAX_BATCH_BYTES: int = 500 * 1024 * 1024
    # Per cycle: max messages one worker reads from IMAP before it stops.
    MAX_BATCH_MESSAGES: int = 64

    # --- Outgoing mail (replies) ---
    # Global kill-switch for SMTP replies (off = all replies refused).
    SMTP_REPLIES_ENABLED: bool = True
    RATE_REPLY_PER_HOUR: int = 20

    # --- IMAP ---
    IMAP_CONNECT_TIMEOUT: int = 15

    # --- Server ---
    HOST: str = "0.0.0.0"
    PORT: int = 8080
    LOG_LEVEL: str = "INFO"
    DB_PATH: str = str(Path.home() / "mail2tg.db")

    @field_validator("ADMIN_TG_IDS", mode="before")
    @classmethod
    def _coerce_ids(cls, v: object) -> str:
        return str(v or "").strip()

    @property
    def healthz_allowed_set(self) -> list[str]:
        return [h.strip() for h in self.HEALTHZ_ALLOWED_IPS.split(",") if h.strip()]

    @property
    def admin_tg_id_set(self) -> set[str]:
        return {t.strip() for t in self.ADMIN_TG_IDS.split(",") if t.strip()}

    @property
    def attachment_max_mb(self) -> int:
        return self.ATTACHMENT_MAX_BYTES // (1024 * 1024)


@lru_cache
def get_settings() -> Settings:
    s = Settings()  # type: ignore[call-arg]
    return s
