import os
from hmac import compare_digest, digest
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import call_ingest
from app.core.crm import caller_phone_digits
from app.core.crm_models import Account, Address, Customer, Incident
from app.core.operations import OperationConflict, utc_now
from app.core.operations_models import CallRecord, OperationEvent, TicketRecord
from app.core.schemas import CallStatus
from app.database import SessionLocal, normalize_text


LookupStatus = Literal["not_found", "needs_clarification", "matched"]
SearchText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class CustomerSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: SearchText | None = None
    full_name: SearchText | None = None
    address: SearchText | None = None
    apartment: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)] | None = None
    account_number: call_ingest.Identifier | None = None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        digits = caller_phone_digits(value)
        if not 7 <= len(digits) <= 15:
            raise ValueError("Недопустимый номер телефона")
        return digits


class VoiceAccount(BaseModel):
    tariff_name: str | None = None
    service_outage: bool | None = None


def enabled_account_fields() -> set[str]:
    fields = {value.strip() for value in os.getenv("IRIS_VOICE_ACCOUNT_FIELDS", "").split(",") if value.strip()}
    if fields - {"tariff_name", "service_outage"}:
        raise RuntimeError("Недопустимое поле в IRIS_VOICE_ACCOUNT_FIELDS")
    return fields


def call_context_token(call_id: str, voice_token: str) -> str:
    return digest(voice_token.encode(), f"iris-voice-context:v1:{call_id}".encode(), "sha256").hex()


def matches_call_context(call_id: str, supplied: str | None, voice_token: str) -> bool:
    return bool(supplied and len(supplied) == 64 and supplied.isascii()
                and compare_digest(supplied, call_context_token(call_id, voice_token)))


def matching_accounts(db: Session, record: CallRecord, criteria: CustomerSearch):
    query = (
        select(Customer.id, Account.number).outerjoin(Account, Customer.id == Account.customer_id)
        .outerjoin(Address, Address.id == Account.address_id)
    )
    if criteria.phone:
        forms = [criteria.phone]
        if len(criteria.phone) == 11 and criteria.phone.startswith("7"):
            forms.append(criteria.phone[1:])
        query = query.where(func.phone_digits(Customer.phone).in_(forms))
    if criteria.full_name:
        query = query.where(func.normalize_text(Customer.full_name) == normalize_text(criteria.full_name))
    if criteria.address:
        address = normalize_text(criteria.address)
        query = query.where(or_(
            func.normalize_text(Address.label) == address,
            func.normalize_text(Address.label + ", кв. " + Account.apartment) == address,
        ))
    if criteria.apartment:
        query = query.where(func.normalize_text(Account.apartment) == normalize_text(criteria.apartment))
    if criteria.account_number:
        query = query.where(Account.number == criteria.account_number)
    if not (criteria.phone or criteria.full_name or criteria.address or criteria.account_number):
        if not record.caller_phone_digest:
            return []
        query = query.where(func.iris_caller_digest(Customer.phone) == record.caller_phone_digest)
    return db.execute(query.limit(2)).all()


def search(call_id: str, criteria: CustomerSearch) -> LookupStatus:
    with SessionLocal() as db:
        record = call_ingest.require_call(db, call_id)
        if record.status != CallStatus.ACTIVE:
            raise OperationConflict("Поиск доступен только во время активного звонка")
        matches = matching_accounts(db, record, criteria)
        if len(matches) > 1:
            return "needs_clarification"
        return "matched" if matches else "not_found"


def confirm(db: Session, call_id: str, account_number: str, user_id: str) -> None:
    record = call_ingest.require_call(db, call_id)
    account = db.get(Account, account_number)
    if (record.status != CallStatus.ACTIVE or account is None
            or record.account_number not in (None, account.number)
            or record.customer_id not in (None, account.customer_id)):
        raise OperationConflict("Подтверждение счёта недоступно")
    if record.identity_confirmed_at is not None:
        return
    record.customer_id = account.customer_id
    record.account_number = account.number
    record.identity_confirmed_at = utc_now()
    for ticket in db.scalars(select(TicketRecord).where(
        TicketRecord.call_id == call_id, TicketRecord.customer_id.is_(None), TicketRecord.account_number.is_(None),
    )):
        ticket.customer_id = account.customer_id
        ticket.account_number = account.number
    db.add(OperationEvent(
        call_id=call_id, type="call.identified", created_at=record.identity_confirmed_at,
        details=f"Личность подтвердил сотрудник {user_id}", resources=["calls", "customers", "tickets", "workspace"],
    ))


def revoke(db: Session, call_id: str, user_id: str) -> None:
    record = call_ingest.require_call(db, call_id)
    if record.status != CallStatus.ACTIVE or record.identity_confirmed_at is None:
        raise OperationConflict("Отзыв подтверждения недоступен")
    for ticket in db.scalars(select(TicketRecord).where(
        TicketRecord.call_id == call_id, TicketRecord.customer_id == record.customer_id,
        TicketRecord.account_number == record.account_number,
    )):
        ticket.customer_id = None
        ticket.account_number = None
    record.identity_confirmed_at = None
    record.customer_id = None
    record.account_number = None
    db.add(OperationEvent(
        call_id=call_id, type="call.identification_revoked", created_at=utc_now(),
        details=f"Сотрудник {user_id} отозвал подтверждение личности",
        resources=["calls", "customers", "tickets", "workspace"],
    ))


def account_for_voice(call_id: str) -> VoiceAccount:
    fields = enabled_account_fields()
    with SessionLocal() as db:
        record = call_ingest.require_call(db, call_id)
        if not fields or record.status != CallStatus.ACTIVE or record.identity_confirmed_at is None:
            raise OperationConflict("Данные счёта недоступны в Voice")
        account = db.get(Account, record.account_number)
        if account is None or account.customer_id != record.customer_id:
            raise OperationConflict("Данные счёта недоступны в Voice")
        return VoiceAccount(
            tariff_name=account.tariff.name if "tariff_name" in fields else None,
            service_outage=db.scalar(select(Incident.id).where(
                Incident.address_id == account.address_id, Incident.status.in_(("open", "investigating")),
            ).limit(1)) is not None if "service_outage" in fields else None,
        )
