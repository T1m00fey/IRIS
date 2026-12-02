from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.auth import require_auditor_or_manager
from app.core.audit import AuditLogList, list_audit_logs
from app.database import get_db


router = APIRouter(
    prefix="/api/v1/audit-logs",
    tags=["Аудит"],
    dependencies=[Depends(require_auditor_or_manager)],
    responses={
        401: {"description": "Требуется вход"},
        403: {"description": "Требуются права руководителя или аудитора"},
    },
)
Database = Annotated[Session, Depends(get_db)]


@router.get("")
def get_audit_logs(
    db: Database,
    action: Annotated[str | None, Query(max_length=120)] = None,
    actor_username: Annotated[str | None, Query(max_length=64)] = None,
    resource_type: Annotated[str | None, Query(max_length=64)] = None,
    resource_id: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditLogList:
    return list_audit_logs(
        db,
        action=action,
        actor_username=actor_username,
        resource_type=resource_type,
        resource_id=resource_id,
        limit=limit,
        offset=offset,
    )
