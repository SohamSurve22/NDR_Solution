"""Unit tests for password hashing and opaque token helpers (no database needed)."""

import pytest

from app.core.auth import (
    hash_password,
    hash_token,
    new_opaque_token,
    verify_password,
)


def test_argon2id_hash_and_verify():
    password_hash = hash_password("correct horse battery staple")
    assert password_hash.startswith("$argon2id$")
    assert "correct horse battery staple" not in password_hash
    assert verify_password(password_hash, "correct horse battery staple") is True


def test_wrong_password_is_rejected():
    password_hash = hash_password("correct horse battery staple")
    assert verify_password(password_hash, "wrong password") is False
    assert verify_password("not-a-hash", "anything") is False
    assert verify_password("", "anything") is False


def test_same_password_produces_different_hashes():
    assert hash_password("same-password-123") != hash_password("same-password-123")


def test_opaque_tokens_are_high_entropy_and_hashed():
    first = new_opaque_token()
    second = new_opaque_token()
    assert first != second
    assert len(first) >= 40
    assert hash_token(first) != first
    assert len(hash_token(first)) == 64
    assert hash_token(first) == hash_token(first)


def test_empty_password_is_rejected():
    with pytest.raises(ValueError):
        hash_password("")
