from datetime import timedelta
import os
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from app.auth import (
    COOKIE_NAME, CurrentUser, Database, SessionToken, demo_enabled, reject_cross_site_write,
    require_manager, require_user, token_hash, utc_now,
)
from app.auth.credentials import DUMMY_HASH, verify_password
from app.auth.models import PreferencesRecord, SessionRecord, UserRecord
from app.auth.totp import generate_totp_secret, totp_uri, verify_totp
from app.core.audit import record_audit


SESSION_LIFETIME = timedelta(hours=12)
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCK_SECONDS = 300
ACCOUNT_LOCK_SECONDS = 900
_login_lock = Lock()
_login_failures: dict[tuple[str, str], tuple[int, float]] = {}

router = APIRouter(prefix="/api/v1/auth", tags=["Авторизация"])
User = Annotated[CurrentUser, Depends(require_user)]
Manager = Annotated[CurrentUser, Depends(require_manager)]


def reset_login_rate_limits() -> None:
    """Clear recorded login failures (used by tests)."""
    with _login_lock:
        _login_failures.clear()


def _login_key(request: Request, username: str) -> tuple[str, str]:
    host = request.client.host if request.client else "unknown"
    return (host, username.casefold())


def _check_login_rate_limit(key: tuple[str, str]) -> None:
    now = monotonic()
    with _login_lock:
        entry = _login_failures.get(key)
        if entry is None:
            return
        attempts, locked_until = entry
        if locked_until > now:
            retry_after = max(1, int(locked_until - now))
            raise HTTPException(
                status_code=429,
                detail="Слишком много неудачных попыток входа. Повторите позже.",
                headers={"Retry-After": str(retry_after)},
            )
        if locked_until > 0:
            _login_failures.pop(key, None)


def _record_login_failure(key: tuple[str, str]) -> None:
    now = monotonic()
    with _login_lock:
        attempts, locked_until = _login_failures.get(key, (0, 0.0))
        if locked_until > 0 and locked_until <= now:
            attempts = 0
        attempts += 1
        next_lock = now + LOGIN_LOCK_SECONDS if attempts >= LOGIN_MAX_ATTEMPTS else 0.0
        _login_failures[key] = (attempts, next_lock)


def _clear_login_failures(key: tuple[str, str]) -> None:
    with _login_lock:
        _login_failures.pop(key, None)


class LoginInput(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    totp_code: Annotated[str | None, StringConstraints(strip_whitespace=True, min_length=6, max_length=12)] = None


class TwoFactorCodeInput(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=6, max_length=12)]


class TwoFactorSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str


class TwoFactorStatusResponse(BaseModel):
    enabled: bool


class Preferences(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    sidebar_collapsed: bool = False
    density: Literal["comfortable", "compact"] = "comfortable"
    summary_expanded: bool = True
    desktop_notifications: bool = False
    sound_notifications: bool = True
    notification_volume: int = Field(default=75, ge=0, le=100)


def secure_cookie(request: Request) -> bool:
    return request.url.scheme == "https" or os.getenv("IRIS_SECURE_COOKIE") == "1"


@router.post("/login", responses={
    401: {"description": "Неверные учётные данные или код 2FA"},
    429: {"description": "Превышен лимит попыток входа"},
})
def login(data: LoginInput, request: Request, response: Response, db: Database, token: SessionToken) -> CurrentUser:
    reject_cross_site_write(request)
    key = _login_key(request, data.username)
    _check_login_rate_limit(key)

    now = utc_now()
    user = db.scalar(select(UserRecord).where(UserRecord.username == data.username.casefold()))
    if user is not None and user.locked_until is not None and user.locked_until > now:
        retry_after = max(1, int((user.locked_until - now).total_seconds()))
        record_audit(
            db, "auth.login.locked", "auth", user.id,
            actor_user_id=user.id, actor_username=user.username, actor_role=user.role,
            request=request, details={"retry_after": retry_after},
        )
        raise HTTPException(
            status_code=429,
            detail="Учётная запись временно заблокирована после серии неудачных попыток.",
            headers={"Retry-After": str(retry_after)},
        )

    valid = verify_password(data.password, user.password_hash if user is not None else DUMMY_HASH)
    if not valid or user is None or (user.demo_only and not demo_enabled()):
        _record_login_failure(key)
        if user is not None:
            if user.locked_until is not None and user.locked_until <= now:
                user.failed_login_attempts = 0
                user.locked_until = None
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= LOGIN_MAX_ATTEMPTS:
                user.locked_until = now + timedelta(seconds=ACCOUNT_LOCK_SECONDS)
            record_audit(
                db, "auth.login.failed", "auth", user.id,
                actor_user_id=user.id, actor_username=user.username, actor_role=user.role,
                request=request, details={"attempts": user.failed_login_attempts},
            )
        else:
            record_audit(
                db, "auth.login.failed", "auth", None,
                actor_username=data.username.casefold(), request=request,
            )
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    if user.totp_enabled:
        if not verify_totp(user.totp_secret, data.totp_code):
            _record_login_failure(key)
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= LOGIN_MAX_ATTEMPTS:
                user.locked_until = now + timedelta(seconds=ACCOUNT_LOCK_SECONDS)
            record_audit(
                db, "auth.login.failed_2fa", "auth", user.id,
                actor_user_id=user.id, actor_username=user.username, actor_role=user.role,
                request=request, details={"attempts": user.failed_login_attempts},
            )
            detail = "Требуется одноразовый код 2FA" if not data.totp_code else "Неверный код 2FA"
            raise HTTPException(status_code=401, detail=detail, headers={"X-2FA-Required": "true"})

    _clear_login_failures(key)
    user.failed_login_attempts = 0
    user.locked_until = None

    principal = CurrentUser.model_validate(user)
    db.execute(delete(SessionRecord).where(SessionRecord.expires_at <= now))
    if token and len(token) == 43:
        db.execute(delete(SessionRecord).where(SessionRecord.token_hash == token_hash(token)))
    new_token = token_urlsafe(32)
    db.add(SessionRecord(token_hash=token_hash(new_token), user_id=user.id, expires_at=now + SESSION_LIFETIME))
    record_audit(db, "auth.login.success", "auth", user.id, user=principal, request=request, commit=False)
    db.commit()

    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        COOKIE_NAME, new_token, max_age=int(SESSION_LIFETIME.total_seconds()),
        secure=secure_cookie(request), httponly=True, samesite="lax",
    )
    return principal


@router.post("/2fa/setup")
def setup_2fa(user: Manager, db: Database, request: Request) -> TwoFactorSetupResponse:
    record = db.get(UserRecord, user.id)
    if record is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    secret = generate_totp_secret()
    record.totp_secret = secret
    record.totp_enabled = False
    record_audit(db, "auth.2fa.setup", "auth", user.id, user=user, request=request, commit=False)
    db.commit()
    return TwoFactorSetupResponse(secret=secret, otpauth_uri=totp_uri(secret, user.username))


@router.post("/2fa/enable")
def enable_2fa(data: TwoFactorCodeInput, user: Manager, db: Database, request: Request) -> TwoFactorStatusResponse:
    record = db.get(UserRecord, user.id)
    if record is None or not record.totp_secret:
        raise HTTPException(status_code=400, detail="Сначала выполните настройку 2FA")
    if not verify_totp(record.totp_secret, data.code):
        raise HTTPException(status_code=400, detail="Неверный код 2FA")
    record.totp_enabled = True
    record_audit(db, "auth.2fa.enabled", "auth", user.id, user=user, request=request, commit=False)
    db.commit()
    return TwoFactorStatusResponse(enabled=True)


@router.post("/2fa/disable")
def disable_2fa(data: TwoFactorCodeInput, user: Manager, db: Database, request: Request) -> TwoFactorStatusResponse:
    record = db.get(UserRecord, user.id)
    if record is None or not record.totp_enabled:
        raise HTTPException(status_code=400, detail="2FA не включена")
    if not verify_totp(record.totp_secret, data.code):
        raise HTTPException(status_code=400, detail="Неверный код 2FA")
    record.totp_enabled = False
    record.totp_secret = None
    record_audit(db, "auth.2fa.disabled", "auth", user.id, user=user, request=request, commit=False)
    db.commit()
    return TwoFactorStatusResponse(enabled=False)


@router.post("/logout", status_code=204)
def logout(request: Request, db: Database, token: SessionToken) -> Response:
    reject_cross_site_write(request)
    if token and len(token) == 43:
        db.execute(delete(SessionRecord).where(SessionRecord.token_hash == token_hash(token)))
        db.commit()
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(COOKIE_NAME, secure=secure_cookie(request), httponly=True, samesite="lax")
    return response


@router.get("/me", responses={401: {"description": "Требуется вход"}})
def me(user: User, response: Response) -> CurrentUser:
    response.headers["Cache-Control"] = "no-store"
    return user


@router.get("/preferences")
def get_preferences(user: User, response: Response, db: Database) -> Preferences:
    response.headers["Cache-Control"] = "no-store"
    record = db.get(PreferencesRecord, user.id)
    return Preferences.model_validate(record) if record is not None else Preferences()


@router.patch("/preferences")
def update_preferences(change: Preferences, user: User, response: Response, db: Database) -> Preferences:
    changes = change.model_dump(exclude_unset=True)
    if changes:
        statement = insert(PreferencesRecord).values(user_id=user.id, **changes)
        db.execute(statement.on_conflict_do_update(index_elements=[PreferencesRecord.user_id], set_=changes))
        db.commit()
    return get_preferences(user, response, db)
