from datetime import UTC, datetime

from fastapi import Request
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import CurrentUser
from app.auth.models import AuditLogRecord


class AuditLogEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: AwareDatetime
    actor_user_id: str | None
    actor_username: str | None
    actor_role: str | None
    action: str
    resource_type: str
    resource_id: str | None
    ip_address: str | None
    details: dict


class AuditLogList(BaseModel):
    items: list[AuditLogEntry]
    total: int


def _with_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def record_audit(
    db: Session,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    *,
    user: CurrentUser | None = None,
    actor_user_id: str | None = None,
    actor_username: str | None = None,
    actor_role: str | None = None,
    request: Request | None = None,
    details: dict | None = None,
    commit: bool = True,
) -> AuditLogRecord:
    entry = AuditLogRecord(
        created_at=datetime.now(UTC).replace(tzinfo=None),
        actor_user_id=user.id if user is not None else actor_user_id,
        actor_username=user.username if user is not None else actor_username,
        actor_role=user.role if user is not None else actor_role,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=request.client.host if request is not None and request.client else None,
        details=details or {},
    )
    db.add(entry)
    if commit:
        db.commit()
    else:
        db.flush()
    return entry


def list_audit_logs(
    db: Session,
    *,
    action: str | None = None,
    actor_username: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> AuditLogList:
    filters = []
    if action:
        filters.append(AuditLogRecord.action == action)
    if actor_username:
        filters.append(AuditLogRecord.actor_username == actor_username.casefold())
    if resource_type:
        filters.append(AuditLogRecord.resource_type == resource_type)
    if resource_id:
        filters.append(AuditLogRecord.resource_id == resource_id)

    total = db.scalar(select(func.count()).select_from(AuditLogRecord).where(*filters)) or 0
    rows = db.scalars(
        select(AuditLogRecord)
        .where(*filters)
        .order_by(AuditLogRecord.created_at.desc(), AuditLogRecord.id.desc())
        .limit(limit)
        .offset(offset)
    )
    items = [
        AuditLogEntry(
            id=row.id,
            created_at=_with_utc(row.created_at),
            actor_user_id=row.actor_user_id,
            actor_username=row.actor_username,
            actor_role=row.actor_role,
            action=row.action,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            ip_address=row.ip_address,
            details=row.details or {},
        )
        for row in rows
    ]
    return AuditLogList(items=items, total=total)
