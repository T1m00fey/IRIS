from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import literal, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.auth import CurrentUser, require_manager, utc_now
from app.core.crm import get_customer, list_customers, with_utc
from app.core.crm_models import Customer, CustomerNoteRecord
from app.core.crm_schemas import CustomerDetail, CustomerList, CustomerSort, CustomerStatus
from app.database import get_db


router = APIRouter(prefix="/api/v1/customers", tags=["CRM"])
Database = Annotated[Session, Depends(get_db)]


class CustomerNoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    request_id: UUID | None = None


class CustomerNote(BaseModel):
    id: int
    text: str
    author_name: str
    created_at: AwareDatetime


def note_data(record: CustomerNoteRecord) -> CustomerNote:
    return CustomerNote(
        id=record.id, text=record.text, author_name=record.author_name, created_at=with_utc(record.created_at),
    )


@router.get("")
def customers(
    db: Database,
    q: Annotated[str | None, Query(max_length=200)] = None,
    status: CustomerStatus | None = None,
    sort: CustomerSort = "name",
    order: Literal["asc", "desc"] = "asc",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CustomerList:
    return list_customers(db, q, status, sort, order == "desc", limit, offset)


@router.get("/{customer_id}", responses={404: {"description": "Клиент не найден"}})
def customer(customer_id: str, db: Database) -> CustomerDetail:
    result = get_customer(db, customer_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    return result


@router.get("/{customer_id}/notes", responses={404: {"description": "Клиент не найден"}})
def list_notes(customer_id: str, db: Database) -> list[CustomerNote]:
    rows = db.scalars(
        select(CustomerNoteRecord).select_from(Customer)
        .outerjoin(CustomerNoteRecord, CustomerNoteRecord.customer_id == Customer.id)
        .where(Customer.id == customer_id)
        .order_by(CustomerNoteRecord.created_at.desc(), CustomerNoteRecord.id.desc())
    )
    notes = []
    for record in rows:
        if record is None:
            return []
        notes.append(note_data(record))
    if not notes:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    return notes


@router.post("/{customer_id}/notes", status_code=201, responses={
    404: {"description": "Клиент не найден"},
    409: {"description": "Идентификатор запроса уже использован для другой заметки"},
})
def create_note(
    customer_id: str, note: CustomerNoteInput, db: Database,
    author: Annotated[CurrentUser, Depends(require_manager)],
) -> CustomerNote:
    request_id = str(note.request_id) if note.request_id else None
    record = db.scalars(
        insert(CustomerNoteRecord).from_select(
            ["customer_id", "author_id", "author_name", "text", "created_at", "request_id"],
            select(Customer.id, literal(author.id), literal(author.full_name), literal(note.text),
                   literal(utc_now()), literal(request_id))
            .where(Customer.id == customer_id),
        ).on_conflict_do_nothing(index_elements=["customer_id", "author_id", "request_id"])
        .returning(CustomerNoteRecord)
    ).one_or_none()
    if record is None and request_id is not None:
        record = db.scalar(select(CustomerNoteRecord).filter_by(
            customer_id=customer_id, author_id=author.id, request_id=request_id,
        ))
        if record is not None and record.text != note.text:
            raise HTTPException(status_code=409, detail="Идентификатор запроса уже использован")
    if record is None:
        db.rollback()
        raise HTTPException(status_code=404, detail="Клиент не найден")
    data = note_data(record)
    db.commit()
    return data
