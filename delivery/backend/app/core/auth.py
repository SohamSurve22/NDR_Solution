"""Authentication primitives: Argon2id passwords, opaque session tokens, RBAC roles."""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy.orm import Session

from app.models import AuthSession, Conversation, ConversationAccessToken, Operator

ROLE_CUSTOMER = "CUSTOMER"
ROLE_OPERATOR = "OPERATOR"
VALID_ROLES = {ROLE_CUSTOMER, ROLE_OPERATOR}

SESSION_COOKIE = "dellivery_session"
CUSTOMER_SESSION_COOKIE = "dellivery_customer_session"
CSRF_COOKIE = "dellivery_csrf"
CSRF_HEADER = "X-CSRF-Token"

DEFAULT_SESSION_TTL_SECONDS = 8 * 60 * 60
CONVERSATION_ACCESS_TTL_SECONDS = 10 * 60

# Argon2id parameters (memory in KiB).
_hasher = PasswordHasher(type=Type.ID, time_cost=3, memory_cost=65536, parallelism=4)


@dataclass(frozen=True)
class Principal:
    role: str
    session_id: int
    conversation_id: int | None = None
    operator_id: int | None = None
    username: str | None = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def session_ttl_seconds() -> int:
    try:
        value = int(os.getenv("SESSION_TTL_SECONDS", str(DEFAULT_SESSION_TTL_SECONDS)))
    except ValueError:
        return DEFAULT_SESSION_TTL_SECONDS
    return value if value > 0 else DEFAULT_SESSION_TTL_SECONDS


def access_token_ttl_seconds() -> int:
    try:
        value = int(os.getenv("CUSTOMER_ACCESS_TTL_SECONDS", str(CONVERSATION_ACCESS_TTL_SECONDS)))
    except ValueError:
        return CONVERSATION_ACCESS_TTL_SECONDS
    return value if value > 0 else CONVERSATION_ACCESS_TTL_SECONDS


# --------------------------------------------------
# Password hashing (Argon2id)
# --------------------------------------------------

def hash_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("password must be a non-empty string")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if not password_hash or not isinstance(password, str):
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


# --------------------------------------------------
# Opaque tokens (stored only as SHA-256 hashes)
# --------------------------------------------------

def new_opaque_token() -> str:
    # 256 bits of entropy from the OS CSPRNG.
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------
# Sessions
# --------------------------------------------------

def create_session(
    db: Session,
    *,
    role: str,
    conversation_id: int | None = None,
    operator_id: int | None = None,
    ttl_seconds: int | None = None,
) -> tuple[str, AuthSession]:
    if role not in VALID_ROLES:
        raise ValueError("unsupported role")
    if role == ROLE_CUSTOMER and conversation_id is None:
        raise ValueError("customer session requires a conversation")
    if role == ROLE_OPERATOR and operator_id is None:
        raise ValueError("operator session requires an operator")
    raw_token = new_opaque_token()
    now = utc_now()
    session = AuthSession(
        token_hash=hash_token(raw_token),
        role=role,
        conversation_id=conversation_id,
        operator_id=operator_id,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds or session_ttl_seconds()),
    )
    db.add(session)
    db.flush()
    return raw_token, session


def get_active_session(db: Session, raw_token: str | None) -> AuthSession | None:
    if not raw_token or not isinstance(raw_token, str):
        return None
    session = (
        db.query(AuthSession)
        .filter(AuthSession.token_hash == hash_token(raw_token))
        .one_or_none()
    )
    if session is None or session.revoked_at is not None:
        return None
    expires_at = _aware(session.expires_at)
    if expires_at is None or expires_at <= utc_now():
        return None
    if session.role not in VALID_ROLES:
        return None
    return session


def resolve_principal(db: Session, raw_token: str | None) -> Principal | None:
    session = get_active_session(db, raw_token)
    if session is None:
        return None
    if session.role == ROLE_OPERATOR:
        operator = db.get(Operator, session.operator_id) if session.operator_id else None
        if operator is None or not operator.is_active or operator.role != ROLE_OPERATOR:
            return None
        return Principal(
            role=ROLE_OPERATOR,
            session_id=session.id,
            operator_id=operator.id,
            username=operator.username,
        )
    if session.role == ROLE_CUSTOMER:
        if session.conversation_id is None:
            return None
        if db.query(Conversation.id).filter(Conversation.id == session.conversation_id).first() is None:
            return None
        return Principal(
            role=ROLE_CUSTOMER,
            session_id=session.id,
            conversation_id=session.conversation_id,
        )
    return None


def revoke_session(db: Session, session: AuthSession) -> None:
    if session.revoked_at is None:
        session.revoked_at = utc_now()
        db.flush()


def revoke_session_by_token(db: Session, raw_token: str | None) -> None:
    if not raw_token:
        return
    session = (
        db.query(AuthSession)
        .filter(AuthSession.token_hash == hash_token(raw_token), AuthSession.revoked_at.is_(None))
        .one_or_none()
    )
    if session is not None:
        revoke_session(db, session)


# --------------------------------------------------
# Conversation-scoped customer access credentials
# --------------------------------------------------

def issue_conversation_access_token(
    db: Session, conversation_id: int, ttl_seconds: int | None = None
) -> str:
    raw_token = new_opaque_token()
    now = utc_now()
    db.add(
        ConversationAccessToken(
            conversation_id=conversation_id,
            token_hash=hash_token(raw_token),
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds or access_token_ttl_seconds()),
        )
    )
    db.flush()
    return raw_token


def consume_conversation_access_token(db: Session, raw_token: str) -> ConversationAccessToken | None:
    if not raw_token or not isinstance(raw_token, str):
        return None
    credential = (
        db.query(ConversationAccessToken)
        .filter(ConversationAccessToken.token_hash == hash_token(raw_token))
        .one_or_none()
    )
    if credential is None or credential.consumed_at is not None:
        return None
    expires_at = _aware(credential.expires_at)
    if expires_at is None or expires_at <= utc_now():
        return None
    if db.query(Conversation.id).filter(Conversation.id == credential.conversation_id).first() is None:
        return None
    credential.consumed_at = utc_now()
    db.flush()
    return credential
