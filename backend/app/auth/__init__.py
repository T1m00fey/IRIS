from datetime import UTC, datetime
from hashlib import sha256
import os
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.models import SessionRecord, UserRecord
from app.core.contact_center.models import WorkforceRecord
from app.core.operations_models import EmployeeRecord
from app.database import SessionLocal, get_db
from app.security import origin_matches


Role = Literal["operator", "manager"]
COOKIE_NAME = "iris_session"
cookie_scheme = APIKeyCookie(name=COOKIE_NAME, scheme_name="IrisSession", auto_error=False)
SessionToken = Annotated[str | None, Depends(cookie_scheme)]
Database = Annotated[Session, Depends(get_db, scope="function")]


class CurrentUser(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: str
    username: str
    full_name: str
    role: Role
    employee_id: str | None
    company: str | None


def demo_enabled() -> bool:
    return os.getenv("IRIS_DEMO") == "1"


def token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def reject_cross_site_write(request: Request) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if not same_browser_origin(request):
        raise HTTPException(status_code=403, detail="Запрос должен исходить из IRIS")


def same_browser_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    try:
        return request.headers.get("sec-fetch-site") != "cross-site" and (
            origin is None or origin_matches(origin, request.url.scheme, request.url.hostname, request.url.port)
        )
    except ValueError:
        return False


def is_operator_employee(db: Session, employee_id: str) -> bool:
    employee = db.get(EmployeeRecord, employee_id)
    workforce = db.get(WorkforceRecord, employee_id)
    return employee is not None and (workforce is None or workforce.role == "operator")


def find_session_user(db: Session, token: str | None) -> UserRecord | None:
    if not token or len(token) != 43:
        return None
    user = db.scalar(
        select(UserRecord)
        .join(SessionRecord, SessionRecord.user_id == UserRecord.id)
        .where(
            SessionRecord.token_hash == token_hash(token),
            SessionRecord.expires_at > utc_now(),
            UserRecord.demo_only.in_([False, demo_enabled()]),
        )
    )
    if user is None or user.role not in ("manager", "operator"):
        return None
    if user.role == "operator" and (user.employee_id is None or not is_operator_employee(db, user.employee_id)):
        return None
    return user


def require_user(request: Request, db: Database, token: SessionToken) -> CurrentUser:
    reject_cross_site_write(request)
    user = find_session_user(db, token)
    if user is None:
        raise HTTPException(status_code=401, detail="Войдите в IRIS")
    return CurrentUser.model_validate(user)


def require_manager(user: Annotated[CurrentUser, Depends(require_user)]) -> CurrentUser:
    if user.role != "manager":
        raise HTTPException(status_code=403, detail="Требуются права руководителя")
    return user


def require_operator(user: Annotated[CurrentUser, Depends(require_user)]) -> CurrentUser:
    if user.role != "operator" or user.employee_id is None:
        raise HTTPException(status_code=403, detail="Требуется учётная запись оператора")
    return user


def session_is_active(request: Request, principal: CurrentUser) -> bool:
    with SessionLocal() as db:
        user = find_session_user(db, request.cookies.get(COOKIE_NAME))
        return (user is not None and user.id == principal.id and user.role == principal.role
                and user.employee_id == principal.employee_id)
