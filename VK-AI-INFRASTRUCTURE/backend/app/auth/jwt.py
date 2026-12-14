"""HS256 Access JWT minting, strict claim validation, and secret rotation support."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import uuid
import jwt
from jwt import InvalidTokenError

from app.core.config import Settings
from app.models.auth import UserRole

ALLOWED_JWT_ALGORITHM = "HS256"
REQUIRED_JWT_CLAIMS = ["sub", "sid", "role", "tv", "jti", "type", "iss", "aud", "iat", "nbf", "exp"]
MIN_SECRET_LENGTH = 32


class JWTConfigError(RuntimeError):
    """Raised when required JWT signing secrets are missing or too weak."""


class JWTValidationError(Exception):
    """Raised when an access token fails cryptographic or claim validation."""


@dataclass(frozen=True)
class AccessTokenClaims:
    """Validated claims extracted from an access JWT."""

    user_id: uuid.UUID
    session_id: uuid.UUID
    role: UserRole
    token_version: int
    jti: str
    exp: int


def _require_secret(raw: str, env_name: str) -> str:
    secret = raw.strip()
    if len(secret) < MIN_SECRET_LENGTH:
        raise JWTConfigError(
            f"{env_name} must be configured with at least {MIN_SECRET_LENGTH} characters."
        )
    return secret


def create_access_token(
    *,
    user_id: uuid.UUID,
    session_id: uuid.UUID,
    role: str,
    token_version: int,
    settings: Settings,
) -> tuple[str, str, int]:
    """Mint a short-lived HS256 access JWT returning (token, jti, expires_in_seconds)."""
    secret = _require_secret(settings.jwt_secret_key.get_secret_value(), "JWT_SECRET_KEY")
    now = datetime.now(timezone.utc)
    ttl_seconds = max(60, int(settings.access_token_expire_minutes) * 60)
    expires_at = now + timedelta(seconds=ttl_seconds)
    jti = str(uuid.uuid4())

    payload = {
        "sub": str(user_id),
        "sid": str(session_id),
        "role": role,
        "tv": int(token_version),
        "jti": jti,
        "type": "access",
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(payload, secret, algorithm=ALLOWED_JWT_ALGORITHM)
    return token, jti, ttl_seconds


def decode_access_token(token: str, settings: Settings) -> AccessTokenClaims:
    """Decode and strictly validate an access JWT, supporting previous-key rotation window."""
    if not token or not token.strip():
        raise JWTValidationError("Missing access token.")

    active_secret = _require_secret(
        settings.jwt_secret_key.get_secret_value(), "JWT_SECRET_KEY"
    )
    secrets_to_try = [active_secret]
    prev = settings.jwt_previous_secret_key.get_secret_value().strip()
    if len(prev) >= MIN_SECRET_LENGTH and prev != active_secret:
        secrets_to_try.append(prev)

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise JWTValidationError("Malformed JWT header.") from exc

    if header.get("alg") != ALLOWED_JWT_ALGORITHM:
        raise JWTValidationError("Unsupported JWT signing algorithm.")

    decoded: dict[str, object] | None = None
    last_exc: Exception | None = None
    for secret in secrets_to_try:
        try:
            decoded = jwt.decode(
                token,
                secret,
                algorithms=[ALLOWED_JWT_ALGORITHM],
                issuer=settings.jwt_issuer,
                audience=settings.jwt_audience,
                options={"require": REQUIRED_JWT_CLAIMS},
            )
            break
        except InvalidTokenError as exc:
            last_exc = exc

    if decoded is None:
        raise JWTValidationError("Invalid or expired access token.") from last_exc

    if decoded.get("type") != "access":
        raise JWTValidationError("Invalid token type.")

    role = decoded.get("role")
    if role not in ("student", "teacher", "admin"):
        raise JWTValidationError("Invalid role claim.")

    tv = decoded.get("tv")
    if isinstance(tv, bool) or not isinstance(tv, int) or tv < 1:
        raise JWTValidationError("Invalid token_version claim.")

    try:
        user_uuid = uuid.UUID(str(decoded["sub"]))
        session_uuid = uuid.UUID(str(decoded["sid"]))
        jti_uuid = uuid.UUID(str(decoded["jti"]))
    except (ValueError, TypeError) as exc:
        raise JWTValidationError("Invalid UUID claim in access token.") from exc

    exp_raw = decoded.get("exp")
    if isinstance(exp_raw, bool) or not isinstance(exp_raw, int):
        raise JWTValidationError("Invalid exp claim.")

    return AccessTokenClaims(
        user_id=user_uuid,
        session_id=session_uuid,
        role=role,  # type: ignore[arg-type]
        token_version=tv,
        jti=str(jti_uuid),
        exp=exp_raw,
    )
