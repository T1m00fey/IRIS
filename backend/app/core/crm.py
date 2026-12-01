import re
from datetime import UTC, datetime

from sqlalchemy import and_, func, literal_column, or_, select, true, union_all
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.crm_models import Account, Address, Customer, Tariff
from app.core.crm_schemas import (
    AccountDetail,
    AccountSummary,
    CustomerDetail,
    CustomerList,
    CustomerSort,
    CustomerStatus,
    CustomerSummary,
    IncidentDetail,
    PaymentDetail,
)
from app.core.operations_models import CallRecord, TicketRecord
from app.database import normalize_text, phone_digits


def caller_phone_digits(phone: str) -> str:
    if not re.fullmatch(r"[+]?[0-9 ().-]+", phone.strip()):
        return ""
    digits = phone_digits(phone)
    return f"7{digits}" if len(digits) == 10 else digits


def customer_for_caller_phone(db: Session, digits: str) -> Customer | None:
    if not 7 <= len(digits) <= 15:
        return None
    forms = [digits, digits[1:]] if len(digits) == 11 and digits.startswith("7") else [digits]
    matches = db.scalars(select(Customer).where(func.phone_digits(Customer.phone).in_(forms)).limit(2)).all()
    return matches[0] if len(matches) == 1 else None


def with_utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None else None


def account_summary(account: Account, address: Address, tariff: Tariff) -> AccountSummary:
    return AccountSummary(
        number=account.number,
        address=f"{address.label}, кв. {account.apartment}" if account.apartment else address.label,
        tariff_name=tariff.name,
        balance_kopecks=account.balance_kopecks,
        service_status=account.service_status,
    )


def account_detail(account: Account) -> AccountDetail:
    return AccountDetail(
        **account_summary(account, account.address, account.tariff).model_dump(),
        speed_mbps=account.tariff.speed_mbps,
        monthly_fee_kopecks=account.tariff.monthly_fee_kopecks,
        equipment=account.equipment,
        active_incidents=[
            IncidentDetail(
                id=incident.id,
                title=incident.title,
                description=incident.description,
                status=incident.status,
                started_at=incident.started_at.replace(tzinfo=UTC),
                estimated_resolution_at=with_utc(incident.estimated_resolution_at),
            )
            for incident in account.address.active_incidents
        ],
        payments=[
            PaymentDetail(
                id=payment.id,
                amount_kopecks=payment.amount_kopecks,
                status=payment.status,
                paid_at=payment.paid_at.replace(tzinfo=UTC),
                credited_at=with_utc(payment.credited_at),
            )
            for payment in account.payments
        ],
    )


def customer_summary(
    customer: Customer,
    primary_account: AccountSummary | None,
    account_count: int,
    last_contact_at: datetime | None,
) -> CustomerSummary:
    return CustomerSummary(
        id=customer.id,
        full_name=customer.full_name,
        phone=customer.phone,
        status=customer.status,
        account_count=account_count,
        primary_account=primary_account,
        last_contact_at=with_utc(last_contact_at),
    )


def last_contact_at():
    last_call = (
        select(CallRecord.started_at.label("contact_at")).where(CallRecord.customer_id == Customer.id)
        .order_by(CallRecord.started_at.desc()).limit(1).correlate(Customer).subquery()
    )
    last_ticket = (
        select(TicketRecord.created_at.label("contact_at")).where(TicketRecord.customer_id == Customer.id)
        .order_by(TicketRecord.created_at.desc()).limit(1).correlate(Customer).subquery()
    )
    contacts = union_all(select(last_call.c.contact_at), select(last_ticket.c.contact_at)).subquery()
    return select(func.max(contacts.c.contact_at)).scalar_subquery()


def primary_account_number():
    return (
        select(Account.number).where(Account.customer_id == Customer.id)
        .order_by(Account.number).limit(1).correlate(Customer).scalar_subquery()
    )


def account_count():
    return select(func.count()).where(Account.customer_id == Customer.id).correlate(Customer).scalar_subquery()


def account_detail_options():
    return (
        joinedload(Account.address).selectinload(Address.active_incidents),
        joinedload(Account.tariff),
        selectinload(Account.payments),
    )


def list_customers(
    db: Session,
    query: str | None,
    status: CustomerStatus | None,
    sort: CustomerSort,
    descending: bool,
    limit: int,
    offset: int,
) -> CustomerList:
    filters = []
    if status is not None:
        filters.append(Customer.status == status)
    query = " ".join(query.split()) if query else ""
    if query:
        name = func.normalize_text(Customer.full_name)
        matches = [
            and_(*(name.contains(token, autoescape=True) for token in normalize_text(query).split())),
            Customer.accounts.any(Account.number.contains(query, autoescape=True)),
        ]
        digits = phone_digits(query)
        if digits and all(character.isdecimal() or character in " +().-" for character in query):
            matches.append(func.phone_digits(Customer.phone).contains(digits, autoescape=True))
        filters.append(or_(*matches))

    if sort == "last_contact_at":
        sort_value = last_contact_at()
    elif sort == "account_count":
        sort_value = account_count()
    else:
        sort_value = {
            "name": func.normalize_text(Customer.full_name),
            "balance": Account.balance_kopecks,
            "address": func.normalize_text(Address.label),
            "tariff": func.normalize_text(Tariff.name),
            "phone": func.phone_digits(Customer.phone),
            "status": Customer.status,
            "account_number": Account.number,
        }[sort]

    def ordering(value):
        return (value.desc() if descending else value.asc()).nulls_last()

    page = select(Customer.id, sort_value.label("sort_value")).where(*filters)
    if sort in ("balance", "address", "tariff", "account_number"):
        page = page.outerjoin(Account, Account.number == primary_account_number()).add_columns(
            Account.number.label("primary_number")
        )
        if sort == "address":
            page = page.outerjoin(Address, Address.id == Account.address_id)
        if sort == "tariff":
            page = page.outerjoin(Tariff, Tariff.id == Account.tariff_id)
    page = page.order_by(ordering(literal_column("sort_value")), Customer.id).limit(limit).offset(offset).subquery()

    count = page.c.sort_value if sort == "account_count" else account_count()
    contact = page.c.sort_value if sort == "last_contact_at" else last_contact_at()
    primary_number = page.c.get("primary_number", None)
    if primary_number is None:
        primary_number = primary_account_number()
    # A left join keeps the total available even when the requested page is empty.
    totals = select(func.count().label("total")).select_from(Customer).where(*filters).subquery()
    rows = db.execute(
        select(Customer, Account, Address, Tariff, count, contact, totals.c.total)
        .select_from(totals)
        .outerjoin(page, true())
        .outerjoin(Customer, Customer.id == page.c.id)
        .outerjoin(Account, Account.number == primary_number)
        .outerjoin(Address, Address.id == Account.address_id)
        .outerjoin(Tariff, Tariff.id == Account.tariff_id)
        .order_by(ordering(page.c.sort_value), Customer.id)
    )
    items = []
    total = 0
    for customer, account, address, tariff, count, last_contact, total in rows:
        if customer is None:
            continue
        primary = account_summary(account, address, tariff) if account else None
        items.append(customer_summary(customer, primary, count, last_contact))
    return CustomerList(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


def get_customer(db: Session, customer_id: str) -> CustomerDetail | None:
    row = db.execute(
        select(Customer, last_contact_at())
        .where(Customer.id == customer_id)
        .options(selectinload(Customer.accounts).options(*account_detail_options()))
    ).one_or_none()
    if row is None:
        return None

    customer, last_contact = row
    accounts = [account_detail(account) for account in customer.accounts]
    summary = customer_summary(
        customer, accounts[0] if accounts else None, len(accounts), last_contact,
    )
    return CustomerDetail(**summary.model_dump(), accounts=accounts)
