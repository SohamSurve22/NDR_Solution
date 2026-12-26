"""Safely provision or update database-backed operator accounts.

Usage examples:
    python scripts/provision_operator.py --from-env
    python scripts/provision_operator.py --username ops --password-stdin
    python scripts/provision_operator.py --disable --username ops

Passwords are hashed with Argon2id and never printed or logged.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.auth import hash_password  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import Operator  # noqa: E402

MIN_PASSWORD_LENGTH = 12


def _read_password(args: argparse.Namespace) -> str:
    if args.password_stdin:
        password = sys.stdin.read().rstrip("\r\n")
    elif args.password:
        password = args.password
    else:
        password = getpass.getpass("Operator password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            raise SystemExit("Passwords do not match")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    return password


def _upsert(username: str, password: str) -> None:
    username = username.strip()
    if not username:
        raise SystemExit("Username must not be empty")
    password_hash = hash_password(password)
    with SessionLocal() as db:
        operator = db.query(Operator).filter(Operator.username == username).one_or_none()
        if operator is None:
            db.add(Operator(username=username, password_hash=password_hash, role="OPERATOR", is_active=True))
            action = "created"
        else:
            operator.password_hash = password_hash
            operator.role = "OPERATOR"
            operator.is_active = True
            action = "updated"
        db.commit()
    print(f"Operator '{username}' {action}.")


def _disable(username: str) -> None:
    with SessionLocal() as db:
        operator = db.query(Operator).filter(Operator.username == username).one_or_none()
        if operator is None:
            raise SystemExit(f"Operator '{username}' not found")
        operator.is_active = False
        db.commit()
    print(f"Operator '{username}' disabled.")


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser(description="Provision database-backed operators (Argon2id).")
    parser.add_argument("--from-env", action="store_true", help="Use OPS_USERNAME and OPS_PASSWORD from the environment.")
    parser.add_argument("--username", help="Operator username.")
    parser.add_argument("--password", help="Password (prefer --password-stdin to avoid shell history).")
    parser.add_argument("--password-stdin", action="store_true", help="Read the password from standard input.")
    parser.add_argument("--disable", action="store_true", help="Deactivate an operator account.")
    args = parser.parse_args()

    try:
        if args.from_env:
            username = os.getenv("OPS_USERNAME", "").strip()
            password = os.getenv("OPS_PASSWORD", "")
            if not username or not password:
                raise SystemExit("OPS_USERNAME and OPS_PASSWORD must be set for --from-env")
            _upsert(username, password)
        elif args.disable:
            if not args.username:
                raise SystemExit("--username is required with --disable")
            _disable(args.username.strip())
        else:
            if not args.username:
                raise SystemExit("--username is required")
            _upsert(args.username, _read_password(args))
    except SQLAlchemyError as exc:
        raise SystemExit("Database error while provisioning operator") from exc


if __name__ == "__main__":
    main()
