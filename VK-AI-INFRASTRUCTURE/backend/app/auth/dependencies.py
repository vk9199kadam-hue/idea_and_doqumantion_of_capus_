"""FastAPI dependencies and error types for authentication, session validation, and RBAC."""

from collections.abc import Callable
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.sessions import (
    AuthServiceUnavailableError,
    AuthenticatedContext,
    AuthenticationError,
    validate_access_token_session,
)
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.auth import User, UserRole
from app.redis.client import get_redis_client
from app.services.metrics import record_auth_event

_bearer_scheme = HTTPBearer(auto_error=False)


class Step4APIError(HTTPException):
    """Consistent HTTP error carrying normalized VK error type + message."""

    def __init__(
        self,
        *,
        status_code: int,
        error_type: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message, headers=headers)
        self.error_type = error_type
        self.message = message


def get_allowed_models_for_user(user: User, settings: Settings) -> list[str]:
    """Return sorted allowed model aliases intersecting deployment allowlist and role policy."""
    deployed = settings.parsed_allowed_gateway_models
    allowed: list[str] = []
    for model in sorted(deployed):
        if model == "vk-campus-reasoning" and user.role == "student" and not settings.student_allow_reasoning:
            continue
        allowed.append(model)
    return allowed


def get_optional_redis():
    """Return Redis client if initialized, else None."""
    try:
        return get_redis_client()
    except RuntimeError:
        return None


async def get_current_context(
    _request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthenticatedContext:
    """Validate Bearer JWT, Redis blacklist, user status/tv, and PostgreSQL sid session state."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        record_auth_event(auth_type="jwt", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message="Missing or malformed Bearer access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    redis_client = get_optional_redis()
    try:
        ctx = await validate_access_token_session(
            db,
            redis_client,
            token=credentials.credentials,
            settings=settings,
        )
        record_auth_event(auth_type="jwt", outcome="success")
        return ctx
    except AuthServiceUnavailableError as exc:
        record_auth_event(auth_type="jwt", outcome="unavailable")
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="auth_backend_unavailable",
            message=str(exc),
        ) from exc
    except AuthenticationError as exc:
        record_auth_event(auth_type="jwt", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def require_roles(*allowed_roles: UserRole) -> Callable[..., AuthenticatedContext]:
    """Build a server-side RBAC dependency permitting only the listed roles."""

    async def _guard(
        ctx: AuthenticatedContext = Depends(get_current_context),
    ) -> AuthenticatedContext:
        if ctx.user.role not in allowed_roles:
            record_auth_event(auth_type="jwt", outcome="blocked")
            raise Step4APIError(
                status_code=status.HTTP_403_FORBIDDEN,
                error_type="forbidden",
                message="You do not have permission to access this resource.",
            )
        return ctx

    return _guard
