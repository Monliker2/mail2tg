"""Fernet encryption helper for IMAP credentials stored in the DB.

The key lives in env (ENCRYPTION_KEY) and is never persisted to the DB itself.
"""
from __future__ import annotations

import base64
import logging
import os

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)

_fernet: Fernet | None = None


def _key_from_env() -> bytes:
    """Resolve the Fernet key: env byte-string (base64) or raw 32 bytes."""
    raw = (os.environ.get("ENCRYPTION_KEY") or "").strip()
    if not raw:
        # Fallback: a stable but dev-only key, so dev runs don't crash.
        log.warning("ENCRYPTION_KEY not set; using a dev-only key. "
                    "Set it in production.")
        raw = base64.urlsafe_b64encode(b"mail2tg-dev-only-key-0000000000").decode()
    # Accept either a valid Fernet key or a plain passphrase (we hash it to 32B).
    try:
        decoded = base64.urlsafe_b64decode(raw.encode())
        if len(decoded) == 32:
            return raw.encode()
    except Exception:  # noqa: BLE001 — not a Fernet key; fall through to hash it
        log.debug("ENCRYPTION_KEY is not a raw Fernet key, hashing it")
    import hashlib

    digest = hashlib.sha256(raw.encode()).digest()
    return base64.urlsafe_b64encode(digest)


def get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(_key_from_env())
    return _fernet


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret (e.g. IMAP password) to an opaque base64 string."""
    return get_fernet().encrypt(plaintext.encode()).decode()


def decrypt_secret(token: str) -> str:
    """Decrypt a stored token; raises InvalidToken on tamper/rotated key."""
    return get_fernet().decrypt(token.encode()).decode()


def decrypt_secret_safe(token: str) -> str | None:
    try:
        return decrypt_secret(token)
    except InvalidToken:
        log.error("failed to decrypt stored secret (key rotated?)")
        return None


# ---- dev helper (used in scripts / tests) ----
def generate_key() -> str:
    return Fernet.generate_key().decode()
