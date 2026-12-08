import os
from datetime import date, datetime, timedelta
from functools import partial
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.api import contact_center
from app.api.operations import stream_events
from app.api.operator_audio import browser_audio_available
from app.auth import CurrentUser, require_operator, session_is_active
from app.core import operations
from app.core.analytics import (
    TERMINAL_CALLS, average_seconds, completed_conversations, connected_call_ids, day_bucket, elapsed_microseconds,
    first_acceptances, line_seconds, local_day, period_start, utc_key,
)
from app.core.contact_center import service
from app.core.contact_center.previews import OfferPreview, OperatorQueueEntry, queue_previews
from app.core.contact_center.schemas import (
    Assignment, CallControlRequest, DepartmentProfile, EmployeeProfile, Identifier, VoiceCommand,
)
from app.core.crm import account_detail, account_detail_options, customer_summary
from app.core.crm_models import Account, Customer
from app.core.crm_schemas import AccountDetail, CustomerDetail
from app.core.operations_models import CallRecord, TicketRecord
from app.core.schemas import Call, CallDetail, CallEvent, CallOutcome, CallStatus, Ticket, TicketStatus


router = APIRouter(prefix="/api/v1/operator", tags=["Оператор"], route_class=contact_center.ContactCenterRoute)
Database = contact_center.Database
LIVE_CALLS = (CallStatus.RINGING, CallStatus.ACTIVE)


def current_employee_id(user: Annotated[CurrentUser, Depends(require_operator)]) -> str:
    if user.employee_id is None:
        raise HTTPException(403, "Требуется учётная запись оператора")
    return user.employee_id


Operator = Annotated[str, Depends(current_employee_id)]


class OperatorNote(contact_center.OperatorNote):
    call_id: str


class NoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: Identifier | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class OperatorCall(CallDetail):
    notes: list[OperatorNote]


class OperatorTicket(contact_center.CaseContext):
    events: list[CallEvent]


class OperatorCustomer(CustomerDetail):
    tickets: list[Ticket]


class OperatorWorkspace(BaseModel):
    employee: EmployeeProfile
    assignment: Assignment | None
    call_id: str | None
    calls: list[Call]
    queue: list[OperatorQueueEntry]
    current_account: AccountDetail | None
    history: list[Call]
    tickets: list[Ticket]
    waiting_calls: int
    open_tickets: int
    voice_available: bool
    browser_audio_available: bool


class PersonalDay(BaseModel):
    date: date
    accepted_calls: int = 0
    resolved_tickets: int = 0


class PersonalOutcome(BaseModel):
    outcome: CallOutcome | Literal["resolved"]
    count: int


class TicketTopic(BaseModel):
    title: str
    count: int


class RecentCall(BaseModel):
    id: str
    caller_phone_masked: str | None
    ended_at: datetime
    outcome: CallOutcome


class PersonalAnalytics(BaseModel):
    from_date: date
    to_date: date
    accepted_calls: int
    resolved_tickets: int
    average_duration_seconds: int | None
    line_seconds: int
    daily: list[PersonalDay]
    outcomes: list[PersonalOutcome]
    topics: list[TicketTopic]
    recent_calls: list[RecentCall]


@router.get("/workspace")
def workspace(employee_id: Operator) -> OperatorWorkspace:
    with service.transaction() as db:
        context = service.workspace(db, employee_id)
        queue = queue_previews(db, service.list_queue(db, employee_id, refresh=False, include_offer=True))
        calls = []
        current_account = None
        if context.assignment and context.assignment.state in ("accepted", "connected"):
            call = db.get(CallRecord, context.assignment.call_id)
            calls = operations.list_calls(db, [CallRecord.id == context.assignment.call_id], 1, 0).items
            if call and call.status == CallStatus.ACTIVE and call.customer_id and call.account_number:
                account = db.get(Account, call.account_number)
                if account and account.customer_id == call.customer_id:
                    current_account = account_detail(account)
        history = operations.list_calls(db, [
            CallRecord.status.not_in(LIVE_CALLS), CallRecord.id.in_(service.operator_call_ids(db, employee_id)),
        ], 30, 0)
        visible = contact_center.case_visibility(db, employee_id)
        tickets = operations.list_tickets(db, [visible], 20, 0, "newest")
        open_tickets = db.scalar(select(func.count()).where(visible, TicketRecord.status != TicketStatus.CLOSED))
    return OperatorWorkspace(
        **context.model_dump(), calls=calls, queue=queue, history=history.items, tickets=tickets.items,
        current_account=current_account,
        waiting_calls=sum(entry.state == "waiting" for entry in queue), open_tickets=open_tickets,
        voice_available=voice_available(), browser_audio_available=browser_audio_available(),
    )


@router.get("/calls/{call_id}")
def call_details(call_id: str, db: Database, employee_id: Operator) -> OperatorCall:
    detail = contact_center.call(call_id, employee_id, db)
    notes = [OperatorNote(call_id=call_id, **note.model_dump()) for note in contact_center.own_notes(db, employee_id, call_id)]
    return OperatorCall(**detail.model_copy(update={
        "events": [event for event in detail.events if event.type != "call.operator_note"],
    }).model_dump(), notes=notes)


@router.post("/calls/{call_id}/notes", status_code=201)
def add_note(call_id: str, note: NoteInput, employee_id: Operator) -> OperatorNote:
    result = contact_center.add_note(call_id, employee_id, contact_center.NoteInput(
        event_id=note.event_id or uuid4().hex, text=note.text,
    ))
    return OperatorNote(call_id=call_id, **result.model_dump())


@router.get("/customers/{customer_id}")
def customer_details(customer_id: str, db: Database, employee_id: Operator) -> OperatorCustomer:
    assigned_calls = service.operator_call_ids(db, employee_id)
    calls = select(CallRecord.account_number, CallRecord.started_at).where(
        CallRecord.customer_id == customer_id, CallRecord.id.in_(assigned_calls),
    )
    ticket_filters = (
        TicketRecord.customer_id == customer_id, contact_center.case_visibility(db, employee_id),
    )
    tickets = select(TicketRecord.account_number, TicketRecord.created_at).where(*ticket_filters)
    activity = calls.union_all(tickets).subquery()
    contacts = db.execute(
        select(activity.c.account_number, func.max(activity.c.started_at)).group_by(activity.c.account_number)
    ).all()
    if not contacts:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    customer = db.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")

    numbers = {number for number, _ in contacts if number is not None}
    accounts = [account_detail(account) for account in db.scalars(
        select(Account).where(Account.customer_id == customer.id, Account.number.in_(numbers))
        .order_by(Account.number).options(*account_detail_options())
    )]
    summary = customer_summary(customer, accounts[0] if accounts else None, len(accounts), max(at for _, at in contacts))
    now = operations.utc_now()
    history = db.execute(operations.ticket_query().where(*ticket_filters).order_by(
        TicketRecord.created_at.desc(), TicketRecord.id,
    ))
    return OperatorCustomer(
        **summary.model_dump(), accounts=accounts,
        tickets=[operations.ticket_item(*ticket, now) for ticket in history],
    )


@router.get("/tickets/{ticket_id}")
def ticket_details(ticket_id: str, db: Database, employee_id: Operator) -> OperatorTicket:
    context = contact_center.case_context(ticket_id, employee_id, db)
    return OperatorTicket(**context.model_dump(), events=contact_center.case_events(ticket_id, employee_id, db))


@router.patch("/status")
def update_status(change: contact_center.PresenceUpdate, employee_id: Operator) -> EmployeeProfile:
    return contact_center.update_status(employee_id, change)


@router.get("/departments")
def departments(db: Database, employee_id: Operator) -> list[DepartmentProfile]:
    return contact_center.departments(employee_id, db)


@router.post("/profile/complete-wrap-up")
def complete_wrap_up(employee_id: Operator) -> EmployeeProfile:
    return contact_center.complete_wrap_up(employee_id)


def voice_available() -> bool:
    return service.enabled() and bool(os.getenv("IRIS_VOICE_TOKEN"))


def require_voice_integration() -> None:
    if not voice_available():
        raise HTTPException(503, "Подключение Voice недоступно")


@router.post("/assignments/{assignment_id}/accept")
def accept(assignment_id: str, employee_id: Operator) -> Assignment:
    require_voice_integration()
    return contact_center.accept(assignment_id, employee_id)


@router.get("/assignments/{assignment_id}/preview")
def assignment_preview(assignment_id: str, db: Database, employee_id: Operator) -> OfferPreview:
    return contact_center.assignment_preview(assignment_id, employee_id, db)


@router.post("/assignments/{assignment_id}/decline")
def decline(assignment_id: str, employee_id: Operator) -> Assignment:
    require_voice_integration()
    return contact_center.decline(assignment_id, employee_id)


@router.post("/assignments/{assignment_id}/control")
def control(assignment_id: str, command: CallControlRequest, employee_id: Operator) -> VoiceCommand:
    require_voice_integration()
    return contact_center.control(assignment_id, command, employee_id)


@router.post("/calls/{call_id}/confirm-summary")
def confirm_summary(call_id: str, employee_id: Operator) -> CallDetail:
    detail = contact_center.confirm_summary(call_id, employee_id)
    return detail.model_copy(update={"events": [event for event in detail.events if event.type != "call.operator_note"]})


@router.get(
    "/events", response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def event_stream(
    request: Request, employee_id: Operator, last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    return await stream_events(
        request, last_event_id, partial(contact_center.operator_events_after, employee_id), authorized=session_is_active,
    )


@router.get("/analytics")
def personal_analytics(
    db: Database, employee_id: Operator, from_date: date | None = None, to_date: date | None = None,
) -> PersonalAnalytics:
    now = operations.utc_now()
    end = to_date or local_day(now)
    if end < date(2, 1, 1) or end == date.max:
        raise HTTPException(status_code=422, detail="Некорректная дата завершения периода")
    start = from_date or end - timedelta(days=6)
    if end < start or (end - start).days >= 366 or start == date.min:
        raise HTTPException(status_code=422, detail="Укажите период от 1 до 366 дней")
    start_at, end_at = period_start(start), period_start(end + timedelta(days=1))
    lower, upper = utc_key(start_at), utc_key(end_at)
    daily = {start + timedelta(days=offset): PersonalDay(date=start + timedelta(days=offset))
             for offset in range((end - start).days + 1)}
    accepted = first_acceptances(employee_id)
    acceptance_day = day_bucket(accepted.c.accepted_at)
    for day, count in db.execute(select(acceptance_day, func.count()).where(
        accepted.c.accepted_at >= lower, accepted.c.accepted_at < upper,
    ).group_by(acceptance_day)):
        daily[date.fromisoformat(day)].accepted_calls = count
    closure_day = day_bucket(TicketRecord.closed_at)
    for day, count in db.execute(select(closure_day, func.count()).where(
        TicketRecord.assigned_employee_id == employee_id, TicketRecord.status == TicketStatus.CLOSED,
        TicketRecord.closed_at >= lower, TicketRecord.closed_at < upper,
        elapsed_microseconds(TicketRecord.created_at, TicketRecord.closed_at).is_not(None),
    ).group_by(closure_day)):
        daily[date.fromisoformat(day)].resolved_tickets = count
    conversations = completed_conversations(accepted, lower, upper)
    total, count = db.execute(select(func.sum(conversations.c.duration), func.count())).one()
    visible = contact_center.case_visibility(db, employee_id)
    history = (
        CallRecord.id.in_(service.operator_call_ids(db, employee_id)),
        CallRecord.id.in_(connected_call_ids(employee_id)),
        CallRecord.status.in_(TERMINAL_CALLS),
        CallRecord.ended_at >= lower, CallRecord.ended_at < upper,
        elapsed_microseconds(CallRecord.started_at, CallRecord.ended_at).is_not(None),
    )
    resolved_call = select(TicketRecord.id).where(
        visible, TicketRecord.call_id == CallRecord.id, TicketRecord.status == TicketStatus.CLOSED,
        TicketRecord.closed_at < upper, elapsed_microseconds(TicketRecord.created_at, TicketRecord.closed_at).is_not(None),
    ).correlate(CallRecord).exists()
    outcome = case((resolved_call, "resolved"), else_=CallRecord.outcome)
    outcomes = db.execute(select(outcome, func.count()).where(*history).group_by(outcome).order_by(outcome))
    recent_calls = db.execute(select(
        CallRecord.id, CallRecord.caller_phone_masked, CallRecord.ended_at, CallRecord.outcome,
    ).where(*history).order_by(CallRecord.ended_at.desc(), CallRecord.id).limit(5))
    topic_title = func.trim(TicketRecord.title)
    # SQLite's built-in lower() only handles ASCII, so normalize Cyrillic in Python.
    topic_rows = db.execute(select(topic_title, func.count()).where(
        visible, TicketRecord.created_at >= lower, TicketRecord.created_at < upper,
    ).group_by(topic_title).order_by(topic_title))
    topics: dict[str, TicketTopic] = {}
    for title, count_by_title in topic_rows:
        title = title.strip()
        if title:
            topic = topics.setdefault(title.lower(), TicketTopic(title=title, count=0))
            topic.count += count_by_title
    return PersonalAnalytics(
        from_date=start, to_date=end, accepted_calls=sum(day.accepted_calls for day in daily.values()),
        resolved_tickets=sum(day.resolved_tickets for day in daily.values()),
        average_duration_seconds=average_seconds(total, count),
        line_seconds=line_seconds(db, employee_id, start_at, end_at, now), daily=list(daily.values()),
        outcomes=[PersonalOutcome(outcome=result, count=quantity) for result, quantity in outcomes],
        topics=sorted(topics.values(), key=lambda topic: (-topic.count, topic.title.lower()))[:5],
        recent_calls=[RecentCall(id=call_id, caller_phone_masked=phone, ended_at=operations.utc(ended), outcome=result)
                      for call_id, phone, ended, result in recent_calls],
    )
