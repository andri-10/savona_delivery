"""Admin command line.

uv run python -m app.cli create-admin --email admin@example.org
    (password from the prompt, or from stdin with --password-stdin)
"""

import argparse
import asyncio
import getpass
import sys

from pydantic import TypeAdapter, ValidationError

from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.errors import AppError
from app.core.logging import configure_logging
from app.modules.identity import service
from app.modules.identity.schemas import Password


async def create_admin(email: str, password: str) -> int:
    async with get_sessionmaker()() as session:
        try:
            user = await service.create_admin(session, email, password)
            await session.commit()
        except AppError as exc:
            print(f"error: {exc.message}", file=sys.stderr)
            return 1
        finally:
            await dispose_engine()
    print(f"Admin {user.email} created (id {user.id}).")
    return 0


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat password: "):
        raise SystemExit("error: passwords do not match")
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-admin", help="create a verified admin account")
    create.add_argument("--email", required=True)
    create.add_argument(
        "--password-stdin", action="store_true", help="read the password from stdin"
    )
    args = parser.parse_args(argv)

    configure_logging(get_settings())
    password = _read_password(args.password_stdin)
    try:
        TypeAdapter(Password).validate_python(password)
    except ValidationError:
        print("error: the password needs 10 to 128 characters", file=sys.stderr)
        return 2
    return asyncio.run(create_admin(args.email, password))


if __name__ == "__main__":
    sys.exit(main())
