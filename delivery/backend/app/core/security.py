
import os
import base64
import hashlib
import hmac

from dotenv import load_dotenv
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


load_dotenv()

# AES-GCM uses a 12-byte nonce.
NONCE_LENGTH = 12

# Version marker allows future encryption format upgrades.
ENCRYPTION_VERSION = b"v1:"

# Additional authenticated data.
AAD = b"dellivery-ndr:v1"


def _load_key(environment_variable: str) -> bytes:
    """
    Load and validate a 32-byte cryptographic key
    from a Base64 environment variable.
    """
    encoded_key = os.getenv(environment_variable)

    if not encoded_key:
        raise RuntimeError(
            f"{environment_variable} is not configured"
        )

    try:
        key = base64.b64decode(
            encoded_key,
            altchars=b"-_",
            validate=True
        )
    except Exception as exc:
        raise RuntimeError(
            f"{environment_variable} is not valid Base64"
        ) from exc

    if len(key) != 32:
        raise RuntimeError(
            f"{environment_variable} must decode to exactly 32 bytes"
        )

    return key


def encrypt_text(plaintext: str) -> bytes:
    """
    Encrypt a string using AES-256-GCM.

    Returns:
        Version marker + nonce + ciphertext + authentication tag.
    """
    if not isinstance(plaintext, str):
        raise TypeError("Plaintext must be a string")

    key = _load_key("ENCRYPTION_KEY")

    # Generate a fresh random nonce for every encryption.
    nonce = os.urandom(NONCE_LENGTH)

    aesgcm = AESGCM(key)

    ciphertext = aesgcm.encrypt(
        nonce,
        plaintext.encode("utf-8"),
        AAD
    )

    return ENCRYPTION_VERSION + nonce + ciphertext


def decrypt_text(encrypted_data: bytes) -> str:
    """
    Decrypt data produced by encrypt_text().
    AES-GCM automatically verifies integrity.
    """
    if not isinstance(encrypted_data, bytes):
        raise TypeError("Encrypted data must be bytes")

    minimum_length = (
        len(ENCRYPTION_VERSION) + NONCE_LENGTH + 16
    )

    if len(encrypted_data) < minimum_length:
        raise ValueError("Encrypted data is incomplete")

    if not encrypted_data.startswith(ENCRYPTION_VERSION):
        raise ValueError("Unsupported encryption version")

    key = _load_key("ENCRYPTION_KEY")

    offset = len(ENCRYPTION_VERSION)

    nonce = encrypted_data[
        offset:offset + NONCE_LENGTH
    ]

    ciphertext = encrypted_data[
        offset + NONCE_LENGTH:
    ]

    aesgcm = AESGCM(key)

    try:
        plaintext = aesgcm.decrypt(
            nonce,
            ciphertext,
            AAD
        )
    except Exception as exc:
        raise ValueError(
            "Decryption failed: data integrity check failed"
        ) from exc

    return plaintext.decode("utf-8")


def phone_hmac(canonical_phone: str) -> str:
    """
    Generate a deterministic HMAC-SHA256 fingerprint.

    Input must already be in canonical international format,
    e.g. +919876543210.
    """
    if not isinstance(canonical_phone, str):
        raise TypeError("Phone number must be a string")

    if not canonical_phone.startswith("+"):
        raise ValueError(
            "Phone number must use canonical international format"
        )

    key = _load_key("HMAC_KEY")

    digest = hmac.new(
        key,
        canonical_phone.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

    return digest
