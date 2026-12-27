"""Session-cookie based authorization dependencies (RBAC enforced server-side)."""

from __future__ import annotations

import logging

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.auth import (
    CUSTOMER_SESSION_COOKIE,
    ROLE_CUSTOMER,
    ROLE_OPERATOR,
    SESSION_COOKIE,
    Principal,
    get_active_session,
    resolve_principal,
)
from app.core.database import get_db

logger = logging.getLogger(__name__)


def get_current_principal(
    request: Request,
    db: Session = Depends(get_db),
) -> Principal:
    raw_token = request.cookies.get(SESSION_COOKIE) or request.cookies.get(CUSTOMER_SESSION_COOKIE)
    principal = resolve_principal(db, raw_token)
    if principal is None:
        logger.warning(
            "Auth rejected on %s: %s",
            request.url.path,
            "missing_cookie" if not raw_token else "invalid_or_expired_session",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
        )
    return principal


def require_operator(
    request: Request,
    db: Session = Depends(get_db),
) -> str:
    """Require an authenticated OPERATOR session from the operator session cookie."""
    raw_token = request.cookies.get(SESSION_COOKIE)
    if raw_token:
        principal = resolve_principal(db, raw_token)
        if principal is None:
            reason = "invalid_or_expired_session" if get_active_session(db, raw_token) is None else "inactive_operator"
            logger.warning("Operator auth rejected on %s: %s", request.url.path, reason)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="authentication required",
            )
        if principal.role != ROLE_OPERATOR or not principal.username:
            logger.warning("Operator auth rejected on %s: wrong_role (%s)", request.url.path, principal.role)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="operator role required",
            )
        return principal.username

    cust_token = request.cookies.get(CUSTOMER_SESSION_COOKIE)
    if cust_token and resolve_principal(db, cust_token) is not None:
        logger.warning("Operator auth rejected on %s: wrong_role (CUSTOMER)", request.url.path)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="operator role required",
        )

    logger.warning("Operator auth rejected on %s: missing_cookie", request.url.path)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="authentication required",
    )


def require_customer_conversation(
    conversation_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> Principal:
    """Customer sessions may only act on their own conversation; operators need their own APIs."""
    raw_token = request.cookies.get(CUSTOMER_SESSION_COOKIE) or request.cookies.get(SESSION_COOKIE)
    if not raw_token:
        logger.warning("Customer auth rejected on %s: missing_cookie", request.url.path)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
        )
    principal = resolve_principal(db, raw_token)
    if principal is None:
        logger.warning("Customer auth rejected on %s: invalid_or_expired_session", request.url.path)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
        )
    if principal.role != ROLE_CUSTOMER:
        logger.warning("Customer auth rejected on %s: wrong_role (%s)", request.url.path, principal.role)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="customer role required",
        )
    if principal.conversation_id != conversation_id:
        logger.warning("Customer auth rejected on %s: conversation_mismatch", request.url.path)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="conversation access denied",
        )
    return principal
