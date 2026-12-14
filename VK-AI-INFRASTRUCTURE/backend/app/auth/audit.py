"""Sanitized append-only audit log helper."""

from typing import Any
import uuid
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.auth import AuditOutcome, AuthAuditLog

_SENSITIVE_KEY_MARKERS = (
    "password",
    "secret",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "prompt",
    "messages",
)


def sanitize_user_agent(user_agent: str | None) -> str | None:
    """Truncate and normalize User-Agent string safely."""
    if not user_agent:
        return None
    cleaned = user_agent.strip()
    return cleaned[:256] if cleaned else None


def sanitize_audit_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Strip sensitive keys recursively before writing JSONB audit metadata."""
    if not details:
        return {}
    sanitized: dict[str, Any] = {}
    for key, val in details.items():
        key_lower = str(key).lower()
        if any(marker in key_lower for marker in _SENSITIVE_KEY_MARKERS):
            sanitized[str(key)] = "[REDACTED]"
        elif isinstance(val, dict):
            sanitized[str(key)] = sanitize_audit_details(val)
        elif isinstance(val, (str, int, float, bool)) or val is None:
            sanitized[str(key)] = val[:500] if isinstance(val, str) else val
        elif isinstance(val, list):
            sanitized[str(key)] = [
                str(item)[:200] if not isinstance(item, dict) else sanitize_audit_details(item)
                for item in val[:25]
            ]
        else:
            sanitized[str(key)] = str(val)[:200]
    return sanitized


async def write_audit_log(
    db: AsyncSession,
    *,
    event_type: str,
    outcome: AuditOutcome,
    actor_user_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuthAuditLog:
    """Append an immutable security audit event into the current SQLAlchemy transaction."""
    entry = AuthAuditLog(
        actor_user_id=actor_user_id,
        target_user_id=target_user_id,
        event_type=event_type,
        outcome=outcome,
        ip_address=ip_address[:64] if ip_address else None,
        user_agent=sanitize_user_agent(user_agent),
        request_id=request_id[:128] if request_id else None,
        details_json=sanitize_audit_details(details),
    )
    db.add(entry)
    return entry
