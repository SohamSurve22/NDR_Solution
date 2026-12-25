
import base64

import pytest

from app.core.security import (
    encrypt_text,
    decrypt_text,
    phone_hmac,
)


@pytest.fixture
def crypto_keys(monkeypatch):
    """Provide independent test keys for each test."""
    encryption_key = base64.urlsafe_b64encode(
        b"E" * 32
    ).decode()

    hmac_key = base64.urlsafe_b64encode(
        b"H" * 32
    ).decode()

    monkeypatch.setenv("ENCRYPTION_KEY", encryption_key)
    monkeypatch.setenv("HMAC_KEY", hmac_key)


def test_encryption_decryption_roundtrip(crypto_keys):
    original = "Customer: Soham, Mumbai"

    encrypted = encrypt_text(original)
    decrypted = decrypt_text(encrypted)

    assert decrypted == original
    assert encrypted != original.encode()


def test_unicode_encryption(crypto_keys):
    original = "à¤¨à¤®à¤¸à¥à¤¤à¥‡! à®µà®£à®•à¯à®•à®®à¯! Hello!"

    encrypted = encrypt_text(original)

    assert decrypt_text(encrypted) == original


def test_same_plaintext_produces_different_ciphertext(crypto_keys):
    original = "9876543210"

    encrypted_one = encrypt_text(original)
    encrypted_two = encrypt_text(original)

    assert encrypted_one != encrypted_two


def test_tampered_ciphertext_is_rejected(crypto_keys):
    encrypted = bytearray(encrypt_text("Sensitive data"))

    # Change one byte in the encrypted payload.
    encrypted[-1] ^= 1

    with pytest.raises(ValueError):
        decrypt_text(bytes(encrypted))


def test_invalid_encrypted_data_is_rejected(crypto_keys):
    with pytest.raises(ValueError):
        decrypt_text(b"invalid")


def test_wrong_encryption_key_is_rejected(crypto_keys, monkeypatch):
    encrypted = encrypt_text("Sensitive data")

    wrong_key = base64.urlsafe_b64encode(
        b"W" * 32
    ).decode()

    monkeypatch.setenv("ENCRYPTION_KEY", wrong_key)

    with pytest.raises(ValueError):
        decrypt_text(encrypted)


def test_missing_encryption_key_is_rejected(monkeypatch):
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)

    with pytest.raises(RuntimeError):
        encrypt_text("Sensitive data")


def test_invalid_encryption_key_length_is_rejected(monkeypatch):
    short_key = base64.urlsafe_b64encode(
        b"SHORT"
    ).decode()

    monkeypatch.setenv("ENCRYPTION_KEY", short_key)

    with pytest.raises(RuntimeError):
        encrypt_text("Sensitive data")


def test_hmac_is_deterministic(crypto_keys):
    phone = "+919876543210"

    fingerprint_one = phone_hmac(phone)
    fingerprint_two = phone_hmac(phone)

    assert fingerprint_one == fingerprint_two


def test_different_phones_produce_different_hmacs(crypto_keys):
    phone_one = phone_hmac("+919876543210")
    phone_two = phone_hmac("+919876543211")

    assert phone_one != phone_two


def test_hmac_does_not_expose_phone_number(crypto_keys):
    phone = "+919876543210"

    fingerprint = phone_hmac(phone)

    assert phone not in fingerprint
    assert len(fingerprint) == 64


def test_phone_without_international_prefix_is_rejected(crypto_keys):
    with pytest.raises(ValueError):
        phone_hmac("9876543210")
