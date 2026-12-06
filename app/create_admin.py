"""Create an administrator account, or promote/reset an existing one.

Usage:
    python -m app.create_admin admin@example.com "First Last"
The password is read from the KORESHA_ADMIN_PASSWORD environment variable, or prompted for
(never passed as an argument, so it stays out of shell history and process lists).
"""

import argparse
import getpass
import os

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.enums import AccountStatus, UserRole
from app.core.security import hash_password, utcnow
from app.models import User
from app.schemas import _email


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("email")
    parser.add_argument("name", nargs="?", default="Koresha Admin")
    args = parser.parse_args()

    email = _email(args.email)
    password = os.environ.get("KORESHA_ADMIN_PASSWORD") or getpass.getpass("Password: ")
    if len(password) < 8:
        raise SystemExit("Password must be at least 8 characters")

    first, _, last = args.name.strip().partition(" ")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, first_name=first, last_name=last, role=UserRole.ADMIN, password_hash="", preferences={})
            db.add(user)
            action = "Created"
        else:
            if user.role == UserRole.TECHNICIAN:
                raise SystemExit("That email belongs to a technician account; use a different email")
            action = "Updated"
        user.role = UserRole.ADMIN
        user.status = AccountStatus.ACTIVE
        if user.email_verified_at is None:
            user.email_verified_at = utcnow()
        user.password_hash = hash_password(password)
        db.commit()
    print(f"{action} administrator {email}")


if __name__ == "__main__":
    main()
