"""Set or reset a user password from the server console.

    python -m app.set_password you@example.com

Prompts for the password twice without echoing it. This is the only way to
create the first password: exposing a "set password" route on a fresh, public
deployment would let whoever finds it first claim the account.
"""

from __future__ import annotations

import getpass
import sys

from sqlalchemy import select

from app import auth
from app.db import SessionLocal
from app.models.user import User


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m app.set_password <email>", file=sys.stderr)
        return 2
    email = argv[1].strip().lower()

    first = getpass.getpass("new password: ")
    if len(first) < auth.MIN_PASSWORD_LENGTH:
        print(
            f"password must be at least {auth.MIN_PASSWORD_LENGTH} characters",
            file=sys.stderr,
        )
        return 2
    if first != getpass.getpass("repeat password: "):
        print("passwords do not match", file=sys.stderr)
        return 2

    with SessionLocal() as session:
        user = session.execute(
            select(User).where(User.email == email)
        ).scalar_one_or_none()
        if user is None:
            print(f"no user with email {email!r}", file=sys.stderr)
            return 1
        user.password_hash = auth.hash_password(first)
        # An operator reset also ends every signed-in session.
        user.session_version = (user.session_version or 0) + 1
        session.commit()
        print(f"password set for {email} (user_id={user.id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
