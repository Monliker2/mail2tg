"""Isolated checks for credential encryption and fail-closed decryption."""

import base64

import pytest
from cryptography.fernet import InvalidToken

from app import crypto


@pytest.fixture
def isolated_crypto(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "unit-test-key-that-is-not-a-production-secret")
    monkeypatch.setattr(crypto, "_fernet", None)
    yield
    monkeypatch.setattr(crypto, "_fernet", None)


def test_password_never_stored_in_plaintext(isolated_crypto):
    password = "unusual-passphrase-9!"
    encrypted = crypto.encrypt_secret(password)
    assert encrypted != password
    assert password not in encrypted
    assert crypto.decrypt_secret(encrypted) == password


def test_modified_ciphertext_cannot_be_decrypted(isolated_crypto):
    encrypted = crypto.encrypt_secret("secret")
    # Flip a byte in the authenticated signature while retaining valid base64.
    token = bytearray(base64.urlsafe_b64decode(encrypted))
    token[-1] ^= 1
    tampered = base64.urlsafe_b64encode(token).decode()
    with pytest.raises(InvalidToken):
        crypto.decrypt_secret(tampered)
    assert crypto.decrypt_secret_safe(tampered) is None


def test_another_key_cannot_decrypt_existing_password(isolated_crypto, monkeypatch):
    encrypted = crypto.encrypt_secret("original")
    monkeypatch.setenv("ENCRYPTION_KEY", "another-isolated-key")
    monkeypatch.setattr(crypto, "_fernet", None)
    assert crypto.decrypt_secret_safe(encrypted) is None
