"""Argon2id password hashing, dummy-timing protection, and policy validation."""

from functools import lru_cache
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from app.core.config import Settings


class PasswordPolicyError(ValueError):
    """Raised when a candidate password violates VK Campus AI security policy."""


def normalize_email(email: str) -> str:
    """Normalize email addresses consistently for lookup and DB storage."""
    return email.strip().lower()


def validate_password_policy(password: str, email: str | None = None) -> None:
    """Enforce password length, character classes, and email local-part exclusion."""
    if len(password) < 10:
        raise PasswordPolicyError("Password must be at least 10 characters long.")
    if len(password) > 128:
        raise PasswordPolicyError("Password must not exceed 128 characters.")

    classes = sum(
        [
            any(ch.islower() for ch in password),
            any(ch.isupper() for ch in password),
            any(ch.isdigit() for ch in password),
            any(not ch.isalnum() and not ch.isspace() for ch in password),
        ]
    )
    if classes < 3:
        raise PasswordPolicyError(
            "Password must contain at least 3 character classes "
            "(uppercase, lowercase, digit, symbol)."
        )

    if email:
        normalized = normalize_email(email)
        local_part = normalized.split("@", 1)[0]
        if len(local_part) >= 3 and local_part in password.lower():
            raise PasswordPolicyError(
                "Password must not contain your email username/local part."
            )


class PasswordService:
    """Wrapper around pwdlib Argon2id hasher with constant-time dummy verification."""

    def __init__(
        self,
        *,
        time_cost: int = 3,
        memory_cost_kib: int = 65536,
        parallelism: int = 1,
    ) -> None:
        self._hasher = PasswordHash(
            (
                Argon2Hasher(
                    time_cost=time_cost,
                    memory_cost=memory_cost_kib,
                    parallelism=parallelism,
                ),
            )
        )
        self._dummy_hash = self._hasher.hash("VK-Dummy-Timing-Guard-99!")

    def hash_password(self, password: str) -> str:
        """Hash a plaintext password with Argon2id."""
        return self._hasher.hash(password)

    def verify_password(self, plain_password: str, password_hash: str) -> bool:
        """Verify plaintext password against stored Argon2id hash."""
        try:
            return bool(self._hasher.verify(plain_password, password_hash))
        except Exception:
            return False

    def verify_dummy(self, plain_password: str) -> None:
        """Run a full Argon2id verify cycle for nonexistent emails to mask timing."""
        try:
            self._hasher.verify(plain_password, self._dummy_hash)
        except Exception:
            pass


@lru_cache
def get_password_service(
    time_cost: int,
    memory_cost_kib: int,
    parallelism: int,
) -> PasswordService:
    """Return cached PasswordService instance tuned to Settings Argon2id parameters."""
    return PasswordService(
        time_cost=time_cost,
        memory_cost_kib=memory_cost_kib,
        parallelism=parallelism,
    )


def password_service_from_settings(settings: Settings) -> PasswordService:
    """Construct/fetch cached PasswordService using Settings."""
    return get_password_service(
        settings.argon2_time_cost,
        settings.argon2_memory_cost_kib,
        settings.argon2_parallelism,
    )
