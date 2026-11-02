"""Create a shop and its owner account (for when public registration is closed).

  FLORAOS_OWNER_PASSWORD='...' python -m scripts.create_shop \\
      --shop-name "Roses Bishkek" --owner-name "Aigul Asanova" --email owner@example.com

The password is NEVER a command-line argument (it would land in shell history and `ps`): it is
read from the FLORAOS_OWNER_PASSWORD environment variable, or, if that is unset, asked for twice
with a hidden prompt. It is never printed. Email/password/timezone are validated with exactly the
same rules as POST /auth/register (RegisterIn). Refuses an email that already exists, and a shop
name that already exists unless --allow-same-shop-name. Writes the same audit row as register.
Prints only non-secret results: shop id, owner id, owner email.

Exit codes: 0 created, 1 refused (duplicate), 2 invalid input.
"""
import argparse
import getpass
import os
import sys

from pydantic import ValidationError
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import Shop
from app.schemas import RegisterIn
from app.services import accounts

PASSWORD_ENV = "FLORAOS_OWNER_PASSWORD"


def read_password() -> str:
    password = os.environ.get(PASSWORD_ENV)
    if password:
        return password
    first = getpass.getpass("Owner password: ")
    if first != getpass.getpass("Repeat password: "):
        raise ValueError("Passwords do not match")
    return first


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    ap.add_argument("--shop-name", required=True)
    ap.add_argument("--owner-name", required=True, help="owner's full name")
    ap.add_argument("--email", required=True, help="owner's login email")
    ap.add_argument("--currency", default="KGS")
    ap.add_argument("--timezone", default="Asia/Bishkek")
    ap.add_argument("--allow-same-shop-name", action="store_true", help="do not refuse a shop name that already exists")
    args, extra = ap.parse_known_args(argv)
    if extra:  # argparse would echo the stray values, which may be a password typed by mistake
        ap.error(f"unrecognized arguments (values hidden); the password is read from {PASSWORD_ENV} or a prompt, never from the command line")

    try:
        password = read_password()
        body = RegisterIn(
            shop_name=args.shop_name, full_name=args.owner_name, email=args.email, password=password,
            currency=args.currency, timezone=args.timezone,
        )
    except ValidationError as e:
        # Only field + message: pydantic's `input` would echo the password.
        for err in e.errors():
            print(f"Invalid {'.'.join(map(str, err['loc']))}: {err['msg']}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2

    with SessionLocal() as db:
        if not args.allow_same_shop_name and db.scalar(
            select(Shop.id).where(func.lower(Shop.name) == body.shop_name.lower())
        ):
            print(f"A shop named {body.shop_name!r} already exists (use --allow-same-shop-name to create another)", file=sys.stderr)
            return 1
        try:
            shop, owner = accounts.create_shop_with_owner(db, body)
        except accounts.EmailTaken:
            print(f"Email {body.email.lower()} is already registered", file=sys.stderr)
            return 1
        db.commit()
        print(f"Created shop id={shop.id} name={shop.name!r}; owner id={owner.id} email={owner.email}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
