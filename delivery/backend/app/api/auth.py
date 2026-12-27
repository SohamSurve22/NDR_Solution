"""Cookie-session authentication endpoints for customers and operators."""

from __future__ import annotations

import hmac
import os
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.schemas import (
    AuthMeResponse,
    CustomerSessionRequest,
    OperatorLoginRequest,
)
from app.core.auth import (
    CSRF_COOKIE,
    CUSTOMER_SESSION_COOKIE,
    ROLE_CUSTOMER,
    ROLE_OPERATOR,
    SESSION_COOKIE,
    consume_conversation_access_token,
    create_session,
    resolve_principal,
    revoke_session_by_token,
    utc_now,
    verify_password,
)
from app.core.database import get_db
from app.models import AuditLog, Operator

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# Paths that do not require a CSRF token even when a stale session cookie exists.
CSRF_EXEMPT_PATHS = {
    "/api/v1/auth/operator/login",
    "/api/v1/auth/customer/session",
}


def _cookie_secure(request: Request) -> bool:
    override = os.getenv("COOKIE_SECURE")
    if override is not None and override.strip():
        return override.strip().lower() in {"1", "true", "yes", "on"}
    forwarded = request.headers.get("x-forwarded-proto", "")
    if forwarded:
        return forwarded.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def _new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def set_auth_cookies(
    response: Response,
    request: Request,
    raw_session: str,
    raw_csrf: str,
    *,
    cookie_name: str = SESSION_COOKIE,
) -> None:
    secure = _cookie_secure(request)
    response.set_cookie(
        key=cookie_name,
        value=raw_session,
        max_age=None,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE,
        value=raw_csrf,
        max_age=None,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_auth_cookies(
    response: Response,
    request: Request,
    *,
    clear_operator: bool = True,
    clear_customer: bool = True,
    clear_csrf: bool = True,
) -> None:
    secure = _cookie_secure(request)
    if clear_operator:
        response.delete_cookie(SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
    if clear_customer:
        response.delete_cookie(CUSTOMER_SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
    if clear_csrf:
        response.delete_cookie(CSRF_COOKIE, path="/", secure=secure, httponly=False, samesite="lax")


def csrf_token_valid(request: Request) -> bool:
    cookie_token = request.cookies.get(CSRF_COOKIE)
    header_token = request.headers.get("x-csrf-token")
    if not cookie_token or not header_token:
        return False
    return hmac.compare_digest(cookie_token, header_token)


def _issue_csrf(request: Request) -> str:
    existing = request.cookies.get(CSRF_COOKIE)
    if existing and len(existing) >= 20:
        return existing
    return _new_csrf_token()


@router.post("/operator/login", response_model=AuthMeResponse)
def operator_login(
    payload: OperatorLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthMeResponse:
    operator = (
        db.query(Operator)
        .filter(Operator.username == payload.username)
        .one_or_none()
    )
    # Always run verification so a missing account does not return faster.
    stored_hash = operator.password_hash if operator is not None else ""
    valid = verify_password(stored_hash, payload.password) if operator is not None else False
    if operator is None or not valid or not operator.is_active or operator.role != ROLE_OPERATOR:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid operator credentials")
    try:
        raw_session, _ = create_session(db, role=ROLE_OPERATOR, operator_id=operator.id)
        operator.last_login_at = utc_now()
        db.add(
            AuditLog(
                actor=f"operator:{operator.username}",
                action="operator_login",
                entity_type="OPERATOR",
                entity_id=str(operator.id),
                details={},
            )
        )
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="unable to create session") from exc
    set_auth_cookies(response, request, raw_session, _issue_csrf(request), cookie_name=SESSION_COOKIE)
    return AuthMeResponse(role=ROLE_OPERATOR, username=operator.username)


@router.post("/customer/session", response_model=AuthMeResponse)
def customer_session(
    payload: CustomerSessionRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthMeResponse:
    credential = consume_conversation_access_token(db, payload.access_token)
    if credential is None:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or expired access credential")
    try:
        raw_session, _ = create_session(
            db,
            role=ROLE_CUSTOMER,
            conversation_id=credential.conversation_id,
        )
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="unable to create session") from exc
    set_auth_cookies(response, request, raw_session, _issue_csrf(request), cookie_name=CUSTOMER_SESSION_COOKIE)
    return AuthMeResponse(role=ROLE_CUSTOMER, conversation_id=credential.conversation_id)


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    scope: str | None = Query(None),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    clear_operator = scope in (None, "operator")
    clear_customer = scope in (None, "customer")
    try:
        if clear_operator:
            revoke_session_by_token(db, request.cookies.get(SESSION_COOKIE))
        if clear_customer:
            revoke_session_by_token(db, request.cookies.get(CUSTOMER_SESSION_COOKIE))
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="unable to revoke session") from exc
    remaining_other = (
        (not clear_operator and bool(request.cookies.get(SESSION_COOKIE)))
        or (not clear_customer and bool(request.cookies.get(CUSTOMER_SESSION_COOKIE)))
    )
    clear_auth_cookies(
        response,
        request,
        clear_operator=clear_operator,
        clear_customer=clear_customer,
        clear_csrf=not remaining_other,
    )
    return {"logged_out": True}


@router.get("/me", response_model=AuthMeResponse)
def me(
    request: Request,
    response: Response,
    scope: str | None = Query(None),
    db: Session = Depends(get_db),
) -> AuthMeResponse:
    principal = None
    if scope == "operator":
        candidate = resolve_principal(db, request.cookies.get(SESSION_COOKIE))
        if candidate is not None and candidate.role == ROLE_OPERATOR:
            principal = candidate
    elif scope == "customer":
        candidate = resolve_principal(db, request.cookies.get(CUSTOMER_SESSION_COOKIE))
        if candidate is None:
            fallback = resolve_principal(db, request.cookies.get(SESSION_COOKIE))
            if fallback is not None and fallback.role == ROLE_CUSTOMER:
                candidate = fallback
        if candidate is not None and candidate.role == ROLE_CUSTOMER:
            principal = candidate
    else:
        principal = resolve_principal(db, request.cookies.get(CUSTOMER_SESSION_COOKIE))
        if principal is None:
            principal = resolve_principal(db, request.cookies.get(SESSION_COOKIE))
    if principal is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required")
    # Make sure the frontend always has a CSRF cookie that matches its header.
    csrf = _issue_csrf(request)
    if csrf != request.cookies.get(CSRF_COOKIE):
        response.set_cookie(
            key=CSRF_COOKIE,
            value=csrf,
            httponly=False,
            secure=_cookie_secure(request),
            samesite="lax",
            path="/",
        )
    return AuthMeResponse(
        role=principal.role,
        username=principal.username,
        conversation_id=principal.conversation_id if principal.role == ROLE_CUSTOMER else None,
    )
