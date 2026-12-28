"""CLI tool for provisioning and managing Web UI team user accounts.

Usage (Windows PowerShell):
    .\\.venv\\Scripts\\python.exe -m scripts.manage_users create --username daniil --role admin
    echo 'StrongPass123!' | .\\.venv\\Scripts\\python.exe -m scripts.manage_users create --username daniil --password-stdin
    .\\.venv\\Scripts\\python.exe -m scripts.manage_users set-password --username daniil
    .\\.venv\\Scripts\\python.exe -m scripts.manage_users deactivate --username friend
    .\\.venv\\Scripts\\python.exe -m scripts.manage_users activate --username friend
    .\\.venv\\Scripts\\python.exe -m scripts.manage_users list
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.exceptions import AppException
from app.core.security import hash_password
from app.repositories.auth_repo import AuthRepository

logger = logging.getLogger("manage_users")


def _resolve_database_url() -> str:
    override = os.environ.get("DATABASE_URL_OVERRIDE", "").strip()
    if override:
        return override
    from app.core.config import settings

    return settings.DATABASE_URL


def _prompt_password(*, from_stdin: bool) -> str:
    if from_stdin:
        raw = sys.stdin.readline()
        password = raw.rstrip("\r\n")
        if not password:
            raise ValueError("Empty password read from stdin.")
        return password
    first = getpass.getpass("Password (min 8 chars): ")
    confirm = getpass.getpass("Confirm password: ")
    if first != confirm:
        raise ValueError("Passwords do not match.")
    return first


async def _run_command(args: argparse.Namespace, database_url: str) -> int:
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            repo = AuthRepository(session)
            now = datetime.now(UTC)

            if args.command == "create":
                password = _prompt_password(from_stdin=bool(args.password_stdin))
                pw_hash = hash_password(password)
                user = await repo.create_user(
                    username=args.username,
                    display_name=args.display_name or args.username,
                    password_hash=pw_hash,
                    role=args.role,
                )
                await session.commit()
                logger.info("Created user '%s' (role=%s, id=%s).", user.username, user.role, user.id)
                return 0

            if args.command == "set-password":
                user_opt = await repo.get_user_by_username(args.username)
                if user_opt is None:
                    logger.error("User '%s' not found.", args.username)
                    return 1
                target_id = user_opt.id
                await repo.release_read_transaction()
                password = _prompt_password(from_stdin=bool(args.password_stdin))
                pw_hash = hash_password(password)
                now = datetime.now(UTC)
                fresh_user = await repo.get_user_by_id_fresh(target_id)
                if fresh_user is None:
                    logger.error("User '%s' no longer exists.", args.username)
                    return 1
                await repo.update_password_hash(fresh_user, pw_hash)
                await repo.bump_token_version(fresh_user.id)
                revoked = await repo.revoke_all_for_user(fresh_user.id, revoked_at=now)
                await session.commit()
                logger.info(
                    "Updated password for '%s', bumped token_version, and revoked %d active sessions.",
                    fresh_user.username,
                    revoked,
                )
                return 0

            if args.command in ("deactivate", "activate"):
                user_opt = await repo.get_user_by_username(args.username)
                if user_opt is None:
                    logger.error("User '%s' not found.", args.username)
                    return 1
                active = args.command == "activate"
                await repo.set_user_active(user_opt, is_active=active)
                revoked = 0
                if not active:
                    await repo.bump_token_version(user_opt.id)
                    revoked = await repo.revoke_all_for_user(user_opt.id, revoked_at=now)
                await session.commit()
                logger.info("User '%s' active=%s (revoked %d sessions).", user_opt.username, active, revoked)
                return 0

            if args.command == "list":
                users = await repo.list_users()
                for u in users:
                    logger.info(
                        "user=%s display=%s role=%s active=%s id=%s",
                        u.username,
                        u.display_name,
                        u.role,
                        u.is_active,
                        u.id,
                    )
                return 0

            return 2
    except (ValueError, AppException) as exc:
        logger.error("ERROR: %s", exc)
        return 1
    except IntegrityError:
        logger.error("ERROR: User '%s' already exists.", getattr(args, "username", ""))
        return 1
    finally:
        await engine.dispose()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage Albion Market Platform Web UI users.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create a new user account.")
    p_create.add_argument("--username", required=True)
    p_create.add_argument("--display-name", default=None)
    p_create.add_argument("--role", choices=("member", "admin"), default="member")
    p_create.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from stdin instead of interactive getpass prompt.",
    )

    p_pw = sub.add_parser("set-password", help="Change password and revoke active sessions.")
    p_pw.add_argument("--username", required=True)
    p_pw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from stdin instead of interactive getpass prompt.",
    )

    p_deact = sub.add_parser("deactivate", help="Deactivate user and revoke all sessions.")
    p_deact.add_argument("--username", required=True)

    p_act = sub.add_parser("activate", help="Re-activate a deactivated user.")
    p_act.add_argument("--username", required=True)

    sub.add_parser("list", help="List all provisioned users.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = _parse_args(argv)
    return asyncio.run(_run_command(args, _resolve_database_url()))


if __name__ == "__main__":
    raise SystemExit(main())
