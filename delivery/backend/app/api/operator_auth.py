"""Session-cookie based authorization dependencies (RBAC enforced server-side)."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.auth import (
    ROLE_CUSTOMER,
    ROLE_OPERATOR,
    SESSION_COOKIE,
    Principal,
    resolve_principal,
)
from app.core.database import get_db


def get_current_principal(
    request: Request,
    db: Session = Depends(get_db),
) -> Principal:
    principal = resolve_principal(db, request.cookies.get(SESSION_COOKIE))
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
        )
    return principal


def require_operator(
    principal: Principal = Depends(get_current_principal),
) -> str:
    """Require an authenticated OPERATOR session. Role comes only from the server session."""
    if principal.role != ROLE_OPERATOR or not principal.username:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="operator role required",
        )
    return principal.username


def require_customer_conversation(
    conversation_id: int,
    principal: Principal = Depends(get_current_principal),
) -> Principal:
    """Customer sessions may only act on their own conversation; operators need their own APIs."""
    if principal.role != ROLE_CUSTOMER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="customer role required",
        )
    if principal.conversation_id != conversation_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="conversation access denied",
        )
    return principal
