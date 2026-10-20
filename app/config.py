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

    # --- Delivery ---
    ATTACHMENT_MAX_BYTES: int = 52_428_800  # 50 MB
    MESSAGE_CHUNK_CHARS: int = 4000
    IDLE_TIMEOUT_SECONDS: int = 2880
    POLL_INTERVAL_SECONDS: int = 60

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
    def admin_tg_id_set(self) -> set[str]:
        return {t.strip() for t in self.ADMIN_TG_IDS.split(",") if t.strip()}

    @property
    def attachment_max_mb(self) -> int:
        return self.ATTACHMENT_MAX_BYTES // (1024 * 1024)


@lru_cache
def get_settings() -> Settings:
    s = Settings()  # type: ignore[call-arg]
    return s
