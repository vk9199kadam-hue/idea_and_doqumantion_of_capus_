"""Management CLI for least-privilege initial administrator bootstrap."""

import argparse
import asyncio
import getpass
import os
import sys
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth.audit import write_audit_log
from app.auth.passwords import (
    PasswordPolicyError,
    normalize_email,
    password_service_from_settings,
    validate_password_policy,
)
from app.core.config import Settings, get_settings
from app.database.session import close_db, get_db_session, init_db
from app.models.auth import User

BOOTSTRAP_ADVISORY_LOCK_ID = 88420401


async def bootstrap_admin_user(
    *,
    email: str,
    password: str,
    full_name: str,
    department: str | None = None,
    must_change_password: bool = False,
    settings: Settings | None = None,
) -> tuple[bool, str]:
    """Create the initial admin using runtime vk_app_user with an advisory transaction lock.

    Returns (created, message). Refuses to overwrite existing admins or duplicate emails.
    """
    cfg = settings or get_settings()
    normalized_email = normalize_email(email)
    if "@" not in normalized_email or len(normalized_email) < 5:
        raise ValueError("A valid administrator email address is required.")

    cleaned_name = full_name.strip()
    if len(cleaned_name) < 2:
        raise ValueError("Administrator full name must contain at least 2 characters.")

    validate_password_policy(password)

    init_db(cfg)
    db_gen = get_db_session()
    db = await anext(db_gen)
    try:
        await db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": BOOTSTRAP_ADVISORY_LOCK_ID})

        active_admin_count = int(
            (
                await db.execute(
                    select(func.count(User.id)).where(
                        User.role == "admin",
                        User.is_active.is_(True),
                    )
                )
            ).scalar_one()
            or 0
        )
        if active_admin_count > 0:
            await db.rollback()
            return False, "Bootstrap skipped: an active administrator already exists."

        existing_user = (
            await db.execute(select(User).where(User.email == normalized_email))
        ).scalar_one_or_none()
        if existing_user is not None:
            await db.rollback()
            raise ValueError(
                f"Cannot bootstrap admin: email '{normalized_email}' is already registered as role '{existing_user.role}'."
            )

        pw_service = password_service_from_settings(cfg)
        admin = User(
            email=normalized_email,
            full_name=cleaned_name,
            department=department.strip() if department and department.strip() else None,
            role="admin",
            password_hash=pw_service.hash_password(password),
            is_active=True,
            is_locked=False,
            must_change_password=must_change_password,
            last_login_at=None,
        )
        db.add(admin)
        try:
            await db.flush()
        except IntegrityError as exc:
            await db.rollback()
            raise ValueError("Cannot bootstrap admin due to duplicate email or campus constraint.") from exc

        await write_audit_log(
            db,
            event_type="admin_bootstrapped",
            outcome="success",
            actor_user_id=admin.id,
            target_user_id=admin.id,
            details={"email": normalized_email, "role": "admin"},
        )
        await db.commit()
        return True, f"Initial administrator created: {normalized_email} ({admin.id})"
    finally:
        await db_gen.aclose()
        await close_db()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VK Campus AI Control Plane CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser("bootstrap-admin", help="Create the initial administrator safely.")
    boot.add_argument("--email", default=os.environ.get("VK_BOOTSTRAP_ADMIN_EMAIL", ""))
    boot.add_argument(
        "--full-name",
        default=os.environ.get("VK_BOOTSTRAP_ADMIN_FULL_NAME", "VK Campus Administrator"),
    )
    boot.add_argument(
        "--department",
        default=os.environ.get("VK_BOOTSTRAP_ADMIN_DEPARTMENT", "IT Infrastructure"),
    )
    boot.add_argument(
        "--must-change-password",
        action="store_true",
        default=os.environ.get("VK_BOOTSTRAP_MUST_CHANGE_PASSWORD", "").lower() == "true",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = _parse_args(argv)
    if args.command == "bootstrap-admin":
        email = args.email.strip()
        if not email:
            print(
                "Error: set VK_BOOTSTRAP_ADMIN_EMAIL or pass --email.",
                file=sys.stderr,
            )
            return 2

        password = os.environ.get("VK_BOOTSTRAP_ADMIN_PASSWORD", "")
        if not password and sys.stdin.isatty():
            password = getpass.getpass("Initial administrator password: ")
        if not password:
            print(
                "Error: set VK_BOOTSTRAP_ADMIN_PASSWORD or enter password via interactive TTY.",
                file=sys.stderr,
            )
            return 2

        try:
            created, message = asyncio.run(
                bootstrap_admin_user(
                    email=email,
                    password=password,
                    full_name=args.full_name,
                    department=args.department,
                    must_change_password=args.must_change_password,
                )
            )
        except (PasswordPolicyError, ValueError) as exc:
            print(f"Bootstrap rejected: {exc}", file=sys.stderr)
            return 1
        print(message)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
