"""Authentication endpoints: login, refresh rotation, logout, logout-all, me, password change."""

from datetime import datetime, timedelta, timezone
import uuid
from fastapi import APIRouter, Body, Depends, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import sanitize_user_agent, write_audit_log
from app.auth.csrf import (
    CSRF_COOKIE_NAME,
    CSRFValidationError,
    REFRESH_COOKIE_NAME,
    generate_csrf_token,
    verify_cookie_csrf,
)
from app.auth.grafana_proxy import (
    GRAFANA_PROXY_COOKIE_NAME,
    GRAFANA_PROXY_COOKIE_PATH,
)
from app.auth.dependencies import (
    Step4APIError,
    get_allowed_models_for_user,
    get_current_context,
    get_optional_redis,
)
from app.auth.jwt import JWTValidationError, decode_access_token
from app.auth.passwords import (
    PasswordPolicyError,
    normalize_email,
    password_service_from_settings,
    validate_password_policy,
)
from app.auth.rate_limit import (
    check_login_rate_limit,
    clear_failed_login_attempts,
    record_failed_login_attempt,
    resolve_client_ip,
)
from app.auth.sessions import (
    AuthenticatedContext,
    AuthenticationError,
    RefreshReuseDetectedError,
    create_login_session,
    revoke_all_user_sessions,
    revoke_single_session,
    rotate_refresh_session,
)
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.auth import User
from app.schemas.auth import (
    AuthActionStatusResponse,
    ChangePasswordRequest,
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    TokenAuthResponse,
    UserPublicResponse,
)
from app.services.metrics import record_auth_event

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
_optional_bearer = HTTPBearer(auto_error=False)


def _to_public_user(user: User, settings: Settings) -> UserPublicResponse:
    return UserPublicResponse(
        id=user.id,
        email=user.email,
        campus_id=user.campus_id,
        full_name=user.full_name,
        department=user.department,
        role=user.role,  # type: ignore[arg-type]
        is_active=user.is_active,
        is_locked=user.is_locked,
        must_change_password=user.must_change_password,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
        allowed_models=get_allowed_models_for_user(user, settings),
    )


def _set_auth_cookies(
    response: Response,
    *,
    refresh_token: str,
    csrf_token: str,
    settings: Settings,
) -> None:
    max_age = max(3600, int(settings.refresh_token_expire_days) * 86400)
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=settings.auth_cookie_secure,
        path="/api/v1/auth",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        samesite="lax",
        secure=settings.auth_cookie_secure,
        path="/",
    )


def _clear_auth_cookies(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path="/api/v1/auth",
        samesite="lax",
        secure=settings.auth_cookie_secure,
    )
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        path="/",
        samesite="lax",
        secure=settings.auth_cookie_secure,
    )
    response.delete_cookie(
        key=GRAFANA_PROXY_COOKIE_NAME,
        path=GRAFANA_PROXY_COOKIE_PATH,
        samesite="lax",
        secure=settings.auth_cookie_secure,
    )


def _request_id(request: Request) -> str:
    return request.headers.get("x-request-id", "").strip()[:128] or str(uuid.uuid4())


@router.post("/login", response_model=TokenAuthResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> TokenAuthResponse:
    """Authenticate campus user credentials and mint an access JWT + refresh session."""
    client_ip = resolve_client_ip(request, settings)
    user_agent = sanitize_user_agent(request.headers.get("user-agent"))
    req_id = _request_id(request)
    email_norm = normalize_email(payload.email)
    redis_client = get_optional_redis()

    limit_decision = await check_login_rate_limit(
        redis_client,
        client_ip=client_ip,
        normalized_email=email_norm,
        settings=settings,
    )
    if not limit_decision.allowed:
        record_auth_event(auth_type="login", outcome="throttled")
        await write_audit_log(
            db,
            event_type="login_throttled",
            outcome="blocked",
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=req_id,
            details={"reason": limit_decision.reason},
        )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_type="rate_limited",
            message="Too many authentication attempts. Please try again shortly.",
            headers={"Retry-After": str(limit_decision.retry_after_seconds)},
        )

    user = (
        await db.execute(select(User).where(User.email == email_norm).with_for_update())
    ).scalar_one_or_none()
    pwd_svc = password_service_from_settings(settings)

    if user is None:
        record_auth_event(auth_type="login", outcome="failure")
        pwd_svc.verify_dummy(payload.password)
        await record_failed_login_attempt(
            redis_client,
            client_ip=client_ip,
            normalized_email=email_norm,
            settings=settings,
        )
        await write_audit_log(
            db,
            event_type="login_failed",
            outcome="failure",
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=req_id,
            details={"reason": "invalid_credentials"},
        )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="invalid_credentials",
            message="Invalid email or password.",
        )

    now = datetime.now(timezone.utc)
    if user.locked_until is not None and user.locked_until > now:
        record_auth_event(auth_type="login", outcome="throttled")
        retry_after = max(1, int((user.locked_until - now).total_seconds()))
        await write_audit_log(
            db,
            event_type="login_throttled",
            outcome="blocked",
            actor_user_id=user.id,
            target_user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=req_id,
            details={"reason": "account_cooldown"},
        )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_type="rate_limited",
            message="Temporary login cooldown is active. Please wait before retrying.",
            headers={"Retry-After": str(retry_after)},
        )

    if not pwd_svc.verify_password(payload.password, user.password_hash):
        record_auth_event(auth_type="login", outcome="failure")
        redis_recorded = await record_failed_login_attempt(
            redis_client,
            client_ip=client_ip,
            normalized_email=email_norm,
            settings=settings,
        )
        user.failed_login_attempts += 1
        # Trigger short capped cooldown only after severe distributed failure threshold (or Redis outage safeguard).
        threshold = settings.auth_distributed_cooldown_fail_max
        if not redis_recorded:
            threshold = max(settings.auth_ip_email_fail_max, 5)
        if user.failed_login_attempts >= threshold:
            cooldown_secs = min(300, max(30, int(settings.auth_cooldown_seconds)))
            user.locked_until = now + timedelta(seconds=cooldown_secs)
            user.failed_login_attempts = 0
            await write_audit_log(
                db,
                event_type="account_cooldown",
                outcome="blocked",
                actor_user_id=user.id,
                target_user_id=user.id,
                ip_address=client_ip,
                user_agent=user_agent,
                request_id=req_id,
                details={"cooldown_seconds": cooldown_secs},
            )
        else:
            await write_audit_log(
                db,
                event_type="login_failed",
                outcome="failure",
                actor_user_id=user.id,
                target_user_id=user.id,
                ip_address=client_ip,
                user_agent=user_agent,
                request_id=req_id,
                details={"reason": "invalid_credentials"},
            )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="invalid_credentials",
            message="Invalid email or password.",
        )

    if not user.is_active or user.is_locked:
        record_auth_event(auth_type="login", outcome="blocked")
        await write_audit_log(
            db,
            event_type="login_failed",
            outcome="blocked",
            actor_user_id=user.id,
            target_user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=req_id,
            details={"reason": "inactive_or_locked"},
        )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="account_disabled",
            message="Account is disabled or locked. Contact an administrator.",
        )

    await clear_failed_login_attempts(
        redis_client,
        client_ip=client_ip,
        normalized_email=email_norm,
    )
    pair = await create_login_session(
        db,
        user=user,
        ip_address=client_ip,
        user_agent=user_agent,
        request_id=req_id,
        settings=settings,
    )

    api_mode = (
        payload.client_mode == "api"
        or request.headers.get("x-auth-client", "").strip().lower() == "api"
    )
    csrf_tok: str | None = None
    if not api_mode:
        csrf_tok = generate_csrf_token(settings)
        _set_auth_cookies(
            response,
            refresh_token=pair.refresh_token,
            csrf_token=csrf_tok,
            settings=settings,
        )

    record_auth_event(auth_type="login", outcome="success")
    return TokenAuthResponse(
        access_token=pair.access_token,
        expires_in=pair.expires_in,
        csrf_token=csrf_tok,
        refresh_token=pair.refresh_token if api_mode else None,
        user=_to_public_user(user, settings),
    )


@router.post("/refresh", response_model=TokenAuthResponse)
async def refresh_session_token(
    request: Request,
    response: Response,
    payload: RefreshRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> TokenAuthResponse:
    """Rotate refresh session atomically; enforces CSRF for cookie-backed browser sessions."""
    client_ip = resolve_client_ip(request, settings)
    user_agent = sanitize_user_agent(request.headers.get("user-agent"))
    req_id = _request_id(request)

    cookie_refresh = request.cookies.get(REFRESH_COOKIE_NAME, "").strip()
    using_cookie = bool(cookie_refresh)
    if using_cookie:
        try:
            verify_cookie_csrf(request, settings)
        except CSRFValidationError as exc:
            record_auth_event(auth_type="refresh", outcome="blocked")
            raise Step4APIError(
                status_code=status.HTTP_403_FORBIDDEN,
                error_type="csrf_failed",
                message=str(exc),
            ) from exc
        raw_token = cookie_refresh
    elif payload and payload.refresh_token:
        raw_token = payload.refresh_token
    else:
        record_auth_event(auth_type="refresh", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message="Missing refresh token.",
        )

    try:
        pair = await rotate_refresh_session(
            db,
            raw_refresh_token=raw_token,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=req_id,
            settings=settings,
        )
    except RefreshReuseDetectedError as exc:
        record_auth_event(auth_type="refresh", outcome="blocked")
        _clear_auth_cookies(response, settings)
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="refresh_reuse_detected",
            message=str(exc),
        ) from exc
    except AuthenticationError as exc:
        record_auth_event(auth_type="refresh", outcome="failure")
        if using_cookie:
            _clear_auth_cookies(response, settings)
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message=str(exc),
        ) from exc

    api_mode = (not using_cookie) and (
        (payload is not None and payload.client_mode == "api")
        or request.headers.get("x-auth-client", "").strip().lower() == "api"
    )
    csrf_tok: str | None = None
    if using_cookie or not api_mode:
        csrf_tok = generate_csrf_token(settings)
        _set_auth_cookies(
            response,
            refresh_token=pair.refresh_token,
            csrf_token=csrf_tok,
            settings=settings,
        )

    record_auth_event(auth_type="refresh", outcome="success")
    return TokenAuthResponse(
        access_token=pair.access_token,
        expires_in=pair.expires_in,
        csrf_token=csrf_tok,
        refresh_token=pair.refresh_token if api_mode else None,
        user=_to_public_user(pair.user, settings),
    )


@router.post("/logout", response_model=AuthActionStatusResponse)
async def logout(
    request: Request,
    response: Response,
    payload: LogoutRequest | None = Body(default=None),
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthActionStatusResponse:
    """Revoke only the current session (sid) and clear cookies without bumping global token_version."""
    cookie_refresh = request.cookies.get(REFRESH_COOKIE_NAME, "").strip()
    if cookie_refresh:
        try:
            verify_cookie_csrf(request, settings)
        except CSRFValidationError as exc:
            raise Step4APIError(
                status_code=status.HTTP_403_FORBIDDEN,
                error_type="csrf_failed",
                message=str(exc),
            ) from exc

    claims = None
    if credentials and credentials.scheme.lower() == "bearer" and credentials.credentials:
        try:
            claims = decode_access_token(credentials.credentials, settings)
        except JWTValidationError:
            claims = None

    raw_refresh = cookie_refresh or (payload.refresh_token if payload else None)
    if claims is None and not raw_refresh:
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message="Authentication session required to log out.",
        )

    await revoke_single_session(
        db,
        get_optional_redis(),
        session_id=claims.session_id if claims else None,
        raw_refresh_token=raw_refresh,
        access_claims=claims,
        ip_address=resolve_client_ip(request, settings),
        user_agent=sanitize_user_agent(request.headers.get("user-agent")),
        request_id=_request_id(request),
    )
    _clear_auth_cookies(response, settings)
    record_auth_event(auth_type="logout", outcome="success")
    return AuthActionStatusResponse(status="logged_out", revoked_sessions=1)


@router.post("/logout-all", response_model=AuthActionStatusResponse)
async def logout_all(
    request: Request,
    response: Response,
    ctx: AuthenticatedContext = Depends(get_current_context),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthActionStatusResponse:
    """Revoke all active refresh sessions and increment global user token_version."""
    user = (
        await db.execute(select(User).where(User.id == ctx.user.id).with_for_update())
    ).scalar_one()
    revoked_count = await revoke_all_user_sessions(
        db,
        get_optional_redis(),
        user=user,
        access_claims=ctx.claims,
        reason="logout_all",
        event_type="logout_all",
        actor_user_id=user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=sanitize_user_agent(request.headers.get("user-agent")),
        request_id=_request_id(request),
    )
    _clear_auth_cookies(response, settings)
    record_auth_event(auth_type="logout_all", outcome="success")
    return AuthActionStatusResponse(status="logged_out_all", revoked_sessions=revoked_count)


@router.get("/me", response_model=UserPublicResponse)
async def get_me(
    ctx: AuthenticatedContext = Depends(get_current_context),
    settings: Settings = Depends(get_settings),
) -> UserPublicResponse:
    """Return sanitized profile and permitted models for the active authenticated user."""
    return _to_public_user(ctx.user, settings)


@router.post("/change-password", response_model=AuthActionStatusResponse)
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    ctx: AuthenticatedContext = Depends(get_current_context),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthActionStatusResponse:
    """Rotate authenticated user's password, clear temp flag, and revoke all existing sessions."""
    user = (
        await db.execute(select(User).where(User.id == ctx.user.id).with_for_update())
    ).scalar_one()

    pwd_svc = password_service_from_settings(settings)
    if not pwd_svc.verify_password(payload.current_password, user.password_hash):
        record_auth_event(auth_type="password_change", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="invalid_current_password",
            message="Current password is incorrect.",
        )
    if payload.current_password == payload.new_password:
        record_auth_event(auth_type="password_change", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="weak_password",
            message="New password must differ from current password.",
        )

    try:
        validate_password_policy(payload.new_password, user.email)
    except PasswordPolicyError as exc:
        record_auth_event(auth_type="password_change", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="weak_password",
            message=str(exc),
        ) from exc

    user.password_hash = pwd_svc.hash_password(payload.new_password)
    user.must_change_password = False

    revoked_count = await revoke_all_user_sessions(
        db,
        get_optional_redis(),
        user=user,
        access_claims=ctx.claims,
        reason="password_changed",
        event_type="password_changed",
        actor_user_id=user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=sanitize_user_agent(request.headers.get("user-agent")),
        request_id=_request_id(request),
    )
    _clear_auth_cookies(response, settings)
    record_auth_event(auth_type="password_change", outcome="success")
    return AuthActionStatusResponse(status="password_changed", revoked_sessions=revoked_count)
