import asyncio
from datetime import timedelta
import os
from secrets import token_urlsafe
from typing import Annotated, Literal

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from starlette.concurrency import run_in_threadpool

from app.auth import (
    COOKIE_NAME, CurrentUser, Database, SessionToken, demo_enabled, is_operator_employee, reject_cross_site_write,
    require_user, token_hash, utc_now,
)
from app.auth.credentials import DUMMY_HASH, verify_password
from app.auth.login_limits import LoginLimits, LoginSettings, rate_limited
from app.auth.models import PreferencesRecord, SessionRecord, UserRecord
from app.database import SessionLocal


SESSION_LIFETIME = timedelta(hours=12)
login_limits = LoginLimits(LoginSettings.from_env())
router = APIRouter(prefix="/api/v1/auth", tags=["Авторизация"])
User = Annotated[CurrentUser, Depends(require_user)]


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class Preferences(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    sidebar_collapsed: bool = False
    density: Literal["comfortable", "compact"] = "comfortable"
    summary_expanded: bool = True
    desktop_notifications: bool = False
    sound_notifications: bool = True
    notification_volume: int = Field(default=75, ge=0, le=100)


def secure_cookie(request: Request) -> bool:
    return not demo_enabled() or request.url.scheme == "https" or os.getenv("IRIS_SECURE_COOKIE") == "1"


@router.post("/login", responses={
    401: {"description": "Неверные учётные данные", "headers": {
        "Retry-After": {"schema": {"type": "integer", "minimum": 1}},
    }},
    429: {"description": "Лимит попыток входа исчерпан или проверка пароля занята", "headers": {
        "Retry-After": {"schema": {"type": "integer", "minimum": 1}},
    }},
})
async def login(data: LoginInput, request: Request, response: Response, token: SessionToken) -> CurrentUser:
    reject_cross_site_write(request)
    username = data.username.casefold()
    login_limits.begin_account_check(username)
    authenticated = None
    try:
        try:
            async with asyncio.timeout(login_limits.settings.password_wait_seconds):
                await login_limits.password_slots.acquire()
        except TimeoutError as error:
            raise rate_limited(1) from error
        try:
            # Keep the slot and the account reservation until the worker finishes.
            with CancelScope(shield=True):
                result = await run_in_threadpool(create_session, username, data.password, token)
                authenticated = result is not None
        finally:
            login_limits.password_slots.release()
    finally:
        retry_after = login_limits.finish_account_check(username, authenticated)

    if result is None:
        raise HTTPException(401, "Неверный логин или пароль", headers={"Retry-After": str(retry_after)})

    principal, new_token = result
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        COOKIE_NAME, new_token, max_age=int(SESSION_LIFETIME.total_seconds()),
        secure=secure_cookie(request), httponly=True, samesite="lax",
    )
    return principal


def create_session(username: str, password: str, token: str | None) -> tuple[CurrentUser, str] | None:
    with SessionLocal.begin() as db:
        user = db.scalar(select(UserRecord).where(UserRecord.username == username))
        valid = verify_password(password, user.password_hash if user is not None else DUMMY_HASH)
        if (not valid or user is None or (user.demo_only and not demo_enabled())
                or user.role not in ("manager", "operator") or (user.role == "operator" and (
                    user.employee_id is None or not is_operator_employee(db, user.employee_id)
                ))):
            return None

        principal = CurrentUser.model_validate(user)
        now = utc_now()
        db.execute(delete(SessionRecord).where(SessionRecord.expires_at <= now))
        if token and len(token) == 43:
            db.execute(delete(SessionRecord).where(SessionRecord.token_hash == token_hash(token)))
        older = select(SessionRecord.token_hash).where(SessionRecord.user_id == user.id).order_by(
            SessionRecord.expires_at.desc(), SessionRecord.token_hash,
        ).offset(7)
        db.execute(delete(SessionRecord).where(SessionRecord.token_hash.in_(older)))
        new_token = token_urlsafe(32)
        db.add(SessionRecord(token_hash=token_hash(new_token), user_id=user.id, expires_at=now + SESSION_LIFETIME))
        return principal, new_token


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
