"""Integrity-protected double-submit CSRF validation and Origin/Referer checks."""

import hashlib
import hmac
import secrets
import time
from urllib.parse import urlparse
from fastapi import Request

from app.core.config import Settings

CSRF_COOKIE_NAME = "vk_csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
REFRESH_COOKIE_NAME = "vk_refresh_token"
MIN_CSRF_SECRET_LENGTH = 32


class CSRFConfigError(RuntimeError):
    """Raised when CSRF_SECRET_KEY is missing or below minimum length."""


class CSRFValidationError(Exception):
    """Raised when cookie-backed browser authentication fails CSRF or origin validation."""


def _require_csrf_secret(settings: Settings) -> bytes:
    secret = settings.csrf_secret_key.get_secret_value().strip()
    if len(secret) < MIN_CSRF_SECRET_LENGTH:
        raise CSRFConfigError(
            f"CSRF_SECRET_KEY must be configured with at least {MIN_CSRF_SECRET_LENGTH} characters."
        )
    return secret.encode("utf-8")


def generate_csrf_token(settings: Settings) -> str:
    """Create an HMAC-signed CSRF token: '<nonce>.<ts>.<hmac_sha256>'."""
    secret = _require_csrf_secret(settings)
    nonce = secrets.token_urlsafe(24)
    ts = str(int(time.time()))
    msg = f"{nonce}.{ts}".encode("utf-8")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return f"{nonce}.{ts}.{sig}"


def verify_csrf_signature(token: str, settings: Settings) -> bool:
    """Verify HMAC signature and expiry window of a CSRF token in constant time."""
    if not token or token.count(".") != 2:
        return False
    nonce, ts_str, provided_sig = token.split(".", 2)
    if not nonce or not ts_str.isdigit() or len(provided_sig) != 64:
        return False

    secret = _require_csrf_secret(settings)
    expected_sig = hmac.new(
        secret, f"{nonce}.{ts_str}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return False

    max_age_seconds = max(3600, int(settings.refresh_token_expire_days) * 86400 + 300)
    age = int(time.time()) - int(ts_str)
    return -60 <= age <= max_age_seconds


def _extract_origin_from_referer(referer: str) -> str:
    parsed = urlparse(referer.strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return ""


def validate_browser_origin(request: Request, settings: Settings) -> None:
    """Validate exact Origin header (with Referer fallback); reject when both absent."""
    allowed = {o.lower() for o in settings.parsed_frontend_origins}
    if not allowed:
        raise CSRFValidationError("Frontend origins are not configured.")

    origin_hdr = request.headers.get("origin", "").strip().rstrip("/").lower()
    if origin_hdr:
        if origin_hdr not in allowed:
            raise CSRFValidationError("Untrusted request Origin.")
        return

    referer_hdr = request.headers.get("referer", "").strip()
    if referer_hdr:
        ref_origin = _extract_origin_from_referer(referer_hdr)
        if not ref_origin or ref_origin not in allowed:
            raise CSRFValidationError("Untrusted request Referer origin.")
        return

    raise CSRFValidationError("Missing both Origin and Referer headers.")


def verify_cookie_csrf(request: Request, settings: Settings) -> None:
    """Enforce Origin/Referer + constant-time signed double-submit CSRF validation."""
    validate_browser_origin(request, settings)

    cookie_val = request.cookies.get(CSRF_COOKIE_NAME, "").strip()
    header_val = request.headers.get(CSRF_HEADER_NAME, "").strip()
    if not cookie_val or not header_val:
        raise CSRFValidationError("Missing CSRF cookie or header.")
    if not hmac.compare_digest(cookie_val, header_val):
        raise CSRFValidationError("CSRF cookie/header mismatch.")
    if not verify_csrf_signature(cookie_val, settings):
        raise CSRFValidationError("Invalid or expired CSRF token signature.")
