import os
from contextlib import contextmanager
from hmac import compare_digest, digest
from threading import Lock
from typing import Annotated, Literal, get_args

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, field_validator
from sqlalchemy import create_engine, event, func, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth import demo_enabled
from app.core import call_ingest
from app.core.crm import caller_phone_digits, with_utc
from app.core.crm_models import Account, Address, Customer, Incident, Payment, Tariff
from app.core.crm_seed import seed_crm
from app.core.operations import OperationConflict
from app.core.operations_models import CallRecord
from app.core.schemas import Call, CallStatus
from app.core.voice_grants import AccountField, signing_key, verify_grant
from app.database import Base, SessionLocal, configure_connection, normalize_text


LookupStatus = Literal["not_found", "needs_clarification", "matched"]
SearchText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
synthetic_engine: Engine | None = None
synthetic_lock = Lock()


class CustomerSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: SearchText | None = None
    full_name: SearchText | None = None
    address: SearchText | None = None
    apartment: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)] | None = None
    account_number: call_ingest.Identifier | None = None
    use_incoming_phone: bool = False

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        digits = caller_phone_digits(value)
        if not 7 <= len(digits) <= 15:
            raise ValueError("Недопустимый номер телефона")
        return digits


class CustomerMatch(BaseModel):
    status: LookupStatus


class VoiceIncident(BaseModel):
    title: str
    status: Literal["open", "investigating"]
    estimated_resolution_at: AwareDatetime | None


class VoiceAccount(BaseModel):
    data_source: Literal["crm", "synthetic"]
    balance_kopecks: int | None = None
    tariff_name: str | None = None
    latest_payment_status: Literal["credited", "pending", "failed", "no_payments"] | None = None
    service_outage: bool | None = None
    active_incidents: list[VoiceIncident] | None = None


class SpecialistRequired(Exception):
    pass


def enabled_account_fields() -> set[str]:
    available = set(get_args(AccountField))
    configured = os.getenv("IRIS_VOICE_ACCOUNT_FIELDS")
    if configured is None:
        return available
    fields = {value.strip() for value in configured.split(",") if value.strip()}
    if fields - available:
        raise RuntimeError("Недопустимое поле в IRIS_VOICE_ACCOUNT_FIELDS")
    return fields


@contextmanager
def configure_accounts():
    global synthetic_engine
    enabled_account_fields()
    signing_key()
    mode = account_mode()
    if mode in ("crm", "specialist"):
        yield
        return
    if mode != "synthetic" or not demo_enabled():
        raise RuntimeError("IRIS_VOICE_ACCOUNT_MODE=synthetic требует IRIS_DEMO=1")

    # Account numbers may overlap the real CRM. Seed and read only from this private database.
    engine = create_engine("sqlite+pysqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        event.listen(engine, "connect", configure_connection)
        Base.metadata.create_all(engine, tables=[Customer.__table__, Address.__table__, Tariff.__table__,
                                               Account.__table__, Payment.__table__, Incident.__table__])
        with Session(engine) as db, db.begin():
            seed_crm(db)
        synthetic_engine = engine
        yield
    finally:
        with synthetic_lock:
            synthetic_engine = None
            engine.dispose()


def account_mode() -> str:
    return os.getenv("IRIS_VOICE_ACCOUNT_MODE", "crm")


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
    if criteria.use_incoming_phone or not (criteria.phone or criteria.full_name or criteria.address or criteria.account_number):
        if not record.caller_phone_digest:
            return []
        query = query.where(func.iris_caller_digest(Customer.phone) == record.caller_phone_digest)
    return db.execute(query.limit(2)).all()


def update_lookup(db: Session, record: CallRecord, criteria: CustomerSearch) -> CustomerMatch:
    synthetic = synthetic_engine is not None
    if synthetic:
        with synthetic_lock, Session(synthetic_engine) as fixtures:
            matches = matching_accounts(fixtures, record, criteria)
    else:
        matches = matching_accounts(db, record, criteria)
    customer_id, account_number = matches[0] if len(matches) == 1 else (None, None)
    status = "needs_clarification" if len(matches) > 1 else "matched" if matches else "not_found"
    record.voice_lookup = {
        "status": status, "synthetic": synthetic, "customer_id": customer_id, "account_number": account_number,
    }
    return CustomerMatch(status=status)


def connect_and_search(call_id: str) -> tuple[Call, CustomerMatch | None]:
    with call_ingest.write_session() as db:
        record = call_ingest.require_call(db, call_id)
        call_ingest.connect_call(db, record)
        result = None
        if record.status == CallStatus.ACTIVE:
            previous = record.voice_lookup
            if previous and "account_number" in previous and previous.get("synthetic") == (synthetic_engine is not None):
                result = CustomerMatch.model_validate(previous)
            else:
                result = update_lookup(db, record, CustomerSearch())
        return call_ingest.current_call(db, record), result


def search(call_id: str, criteria: CustomerSearch) -> CustomerMatch:
    with call_ingest.write_session() as db:
        record = call_ingest.require_call(db, call_id)
        if record.status != CallStatus.ACTIVE:
            raise OperationConflict("Поиск доступен только во время активного звонка")
        return update_lookup(db, record, criteria)


def account_for_voice(call_id: str, field: AccountField | None = None, provider_grant: str | None = None) -> VoiceAccount:
    fields = enabled_account_fields()
    if field is not None:
        fields.intersection_update({field})
    with SessionLocal() as db:
        db.execute(text("BEGIN"))
        record = call_ingest.require_call(db, call_id)
        if record.status != CallStatus.ACTIVE:
            raise OperationConflict("Данные доступны только во время активного звонка")
        if not fields or account_mode() == "specialist":
            raise SpecialistRequired
        lookup = record.voice_lookup or {}
        synthetic = synthetic_engine is not None
        customer_id, account_number = lookup.get("customer_id"), lookup.get("account_number")
        if (lookup.get("status") != "matched" or lookup.get("synthetic") != synthetic
                or not customer_id or not account_number):
            raise OperationConflict("Уточните данные для поиска счёта")
        if synthetic:
            with synthetic_lock, Session(synthetic_engine) as fixtures:
                return read_account(fixtures, customer_id, account_number, fields, "synthetic")
        fields.intersection_update(verify_grant(
            provider_grant, call_id=call_id, customer_id=customer_id, account_number=account_number,
        ))
        if not fields:
            raise SpecialistRequired
        return read_account(db, customer_id, account_number, fields, "crm")


def read_account(
    db: Session, customer_id: str, account_number: str, fields: set[str], data_source: Literal["crm", "synthetic"],
) -> VoiceAccount:
    account = db.get(Account, account_number)
    if account is None or account.customer_id != customer_id:
        raise SpecialistRequired
    values = {}
    if "balance_kopecks" in fields:
        values["balance_kopecks"] = account.balance_kopecks
    if "tariff_name" in fields:
        values["tariff_name"] = account.tariff.name
    if "latest_payment_status" in fields:
        values["latest_payment_status"] = db.scalar(select(Payment.status).where(
            Payment.account_number == account.number,
        ).order_by(Payment.paid_at.desc(), Payment.id.desc()).limit(1)) or "no_payments"
    if fields.intersection({"service_outage", "active_incidents"}):
        incidents = db.scalars(select(Incident).where(
            Incident.address_id == account.address_id, Incident.status.in_(("open", "investigating")),
        ).order_by(Incident.started_at.desc(), Incident.id).limit(5)).all()
        if "service_outage" in fields:
            values["service_outage"] = bool(incidents)
        if "active_incidents" in fields:
            values["active_incidents"] = [VoiceIncident(
                title=incident.title, status=incident.status,
                estimated_resolution_at=with_utc(incident.estimated_resolution_at),
            ) for incident in incidents]
    return VoiceAccount(data_source=data_source, **values)
