import re

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, selectinload

from app.core.contact_center.schemas import QueueEntry
from app.core.crm_models import Account, Customer
from app.core.operations import call_query
from app.core.operations_models import CallRecord
from app.core.schemas import Handoff


class OperatorQueueEntry(QueueEntry):
    customer_name: str | None
    reason: str | None
    summary: str | None


class OfferPreview(BaseModel):
    summary: str | None
    customer_request: str | None = None
    customer_report: str | None = None
    verified_facts: list[str] = Field(default_factory=list)
    actions_taken: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    open_question: str | None = None
    secondary_questions: list[str] = Field(default_factory=list)


REDACTED = "[скрыто]"
SENSITIVE_VALUES = re.compile(
    r"(?:\bадрес обращения[ \t]+—[ \t]+[^\n]+"
    r"|\b(?:адрес(?:\s+подключения)?|тариф|баланс|задолженность|сумма(?:\s+платежа)?)[ \t]*[:=][ \t]*[^;\n!?]+"
    r"|\b(?:ул\.|улица|проспект|пр-кт|пр\.|переулок|пер\.|шоссе|бульвар|бул\.|набережная|наб\.|аллея)\s+[^;\n!?]+"
    r"|\b(?:д\.|дом|кв\.?|квартир[аеуы]|корпус|подъезд|домофон)\s*№?\s*\d+[а-я]?"
    r"|\b(?:pin|пин(?:[- ]код)?|код(?:\s+подтверждения|\s+из\s+смс)?|пароль|паспорт|инн|снилс|лицевой\s+сч[её]т)"
    r"(?:[ \t]*[:=№–-][ \t]*[^\s,;]+|[ \t]+\d+(?:[ \t-]+\d+)*)"
    r"|\b(?:баланс|задолженность|остаток|сумма(?:\s+платежа)?)[ \t]+[+−-]?\d+(?:[.,\s]\d+)*"
    r"|\b[\w.+-]+@[\w.-]+\.\w+\b"
    r"|(?<!\w)[+−-]?\d+(?:[.,\s]\d+)*\s*(?:₽|р\.(?=\s|$)|руб(?:лей|ля|ль)?\b|коп(?:еек|ейки|ейка)?\b)"
    r"|(?<!\w)\+?\(?\d(?:[ \t().\-–]*\d){3,}(?!\w))",
    re.IGNORECASE,
)
CUSTOMER_ACCOUNTS = (
    selectinload(Customer.accounts).joinedload(Account.address),
    selectinload(Customer.accounts).joinedload(Account.tariff),
)


def redact(text: str | None, literals: re.Pattern[str] | None) -> str | None:
    if not text:
        return None
    if literals:
        text = literals.sub(REDACTED, text)
    return SENSITIVE_VALUES.sub(REDACTED, text).strip() or None


def customer_requisites(call: CallRecord, customer: Customer | None) -> re.Pattern[str] | None:
    values = {call.account_number}
    if customer:
        values.update((customer.id, customer.phone))
        for account in customer.accounts:
            values.update((account.number, account.address.label, account.tariff.name))
    parts = [r"\s+".join(map(re.escape, value.split())) for value in values if value and value.strip()]
    if parts:
        return re.compile(r"(?<!\w)(?:" + "|".join(sorted(parts, key=len, reverse=True)) + r")(?!\w)", re.IGNORECASE)
    return None


def preview_texts(call: CallRecord, customer: Customer | None) -> tuple[Handoff | None, re.Pattern[str] | None, str | None]:
    handoff = Handoff.model_validate(call.handoff) if call.handoff else None
    literals = customer_requisites(call, customer)
    summary = call.summary or (handoff.summary if handoff else None)
    return handoff, literals, redact(summary, literals)


def excerpt(text: str | None, limit: int = 160) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def queue_previews(db: Session, entries: list[QueueEntry]) -> list[OperatorQueueEntry]:
    if not entries:
        return []
    query = call_query().with_only_columns(CallRecord, Customer).options(*CUSTOMER_ACCOUNTS)
    calls = {call.id: (call, customer) for call, customer in db.execute(
        query.where(CallRecord.id.in_([entry.call_id for entry in entries])),
    )}
    result = []
    for entry in entries:
        call, customer = calls[entry.call_id]
        handoff, literals, summary = preview_texts(call, customer)
        reason = redact(handoff.customer_request, literals) if handoff else summary
        result.append(OperatorQueueEntry(
            **entry.model_dump(), customer_name=customer.full_name if customer else None,
            reason=excerpt(reason or summary), summary=excerpt(summary),
        ))
    return result


def offer_preview(db: Session, call: CallRecord) -> OfferPreview:
    customer = db.get(Customer, call.customer_id, options=CUSTOMER_ACCOUNTS) if call.customer_id else None
    handoff, literals, summary = preview_texts(call, customer)
    if not handoff:
        return OfferPreview(summary=summary)

    def clean_list(values: list[str]) -> list[str]:
        return [value for item in values if (value := redact(item, literals))]

    return OfferPreview(
        summary=summary, customer_request=redact(handoff.customer_request, literals),
        customer_report=redact(handoff.customer_report, literals),
        verified_facts=clean_list([fact.text for fact in handoff.verified_facts]),
        actions_taken=clean_list(handoff.actions_taken), assumptions=clean_list(handoff.assumptions),
        open_question=redact(handoff.open_question, literals), secondary_questions=clean_list(handoff.secondary_questions),
    )
