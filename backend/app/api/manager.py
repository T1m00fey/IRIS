from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, cast, func, Integer, or_, select

from app.api.contact_center import Database
from app.core import operations
from app.core.analytics import (
    MOSCOW_OFFSET, TERMINAL_CALLS, average_seconds, completed_conversations, day_bucket,
    elapsed_microseconds, first_acceptances, local_day, period_start, utc_key,
)
from app.core.contact_center import service
from app.core.contact_center.models import AssignmentRecord, DepartmentRecord, QueueRecord
from app.core.contact_center.schemas import Code, DepartmentProfile, Identifier
from app.core.operations_models import CallRecord, EmployeeRecord, TicketRecord
from app.core.schemas import CallOutcome, CallStatus, TicketPriority, TicketStatus


router = APIRouter(prefix="/api/v1/manager", tags=["Руководитель"])
SnapshotState = Literal["waiting", "offered", "connecting", "connected"]


class ManagerAssignment(BaseModel):
    id: str
    employee_id: str
    employee_name: str
    state: Literal["offered", "accepted", "connected"]
    offered_at: datetime
    expires_at: datetime | None
    accepted_at: datetime | None
    connected_at: datetime | None


class ManagerQueueItem(BaseModel):
    call_id: str
    department: str
    state: SnapshotState
    priority: TicketPriority
    category: str | None
    queued_at: datetime
    waiting_seconds: int
    assignment: ManagerAssignment | None


class ContactCenterSnapshot(BaseModel):
    enabled: bool
    departments: list[DepartmentProfile]
    total: int
    limit: int
    offset: int
    items: list[ManagerQueueItem]


@router.get("/contact-center")
def contact_center_snapshot(
    db: Database,
    department: Code | None = None,
    state: SnapshotState | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ContactCenterSnapshot:
    now = operations.utc_now()
    queue = select(QueueRecord).join(CallRecord).where(
        CallRecord.status == CallStatus.ACTIVE,
        QueueRecord.state.in_(("waiting", "offered", "connecting", "connected")),
    )
    if department is not None:
        queue = queue.where(QueueRecord.department == department)
    if state is not None:
        queue = queue.where(QueueRecord.state == state)

    total = db.scalar(select(func.count()).select_from(queue.subquery()))
    rows = db.execute(
        queue.add_columns(AssignmentRecord, EmployeeRecord.full_name)
        .outerjoin(AssignmentRecord, and_(
            AssignmentRecord.call_id == QueueRecord.call_id,
            or_(
                AssignmentRecord.state == "connected",
                and_(AssignmentRecord.state.in_(("offered", "accepted")), AssignmentRecord.expires_at > now),
            ),
        ))
        .outerjoin(EmployeeRecord, EmployeeRecord.id == AssignmentRecord.employee_id)
        .order_by(
            case((QueueRecord.priority == "high", 0), (QueueRecord.priority == "normal", 1), else_=2),
            QueueRecord.queued_at, QueueRecord.call_id,
        )
        .limit(limit).offset(offset)
    )
    items = []
    for entry, assignment, employee_name in rows:
        operator = None
        if assignment is not None and employee_name is not None:
            operator = ManagerAssignment(
                id=assignment.id, employee_id=assignment.employee_id, employee_name=employee_name,
                state=assignment.state, offered_at=operations.utc(assignment.offered_at),
                expires_at=operations.utc(assignment.expires_at), accepted_at=operations.utc(assignment.accepted_at),
                connected_at=operations.utc(assignment.connected_at),
            )
        items.append(ManagerQueueItem(
            call_id=entry.call_id, department=entry.department, state=entry.state,
            priority=entry.priority, category=entry.category, queued_at=operations.utc(entry.queued_at),
            waiting_seconds=operations.duration_seconds(entry.queued_at, entry.waiting_ended_at or now),
            assignment=operator,
        ))

    return ContactCenterSnapshot(
        enabled=service.enabled(), departments=service.list_departments(db),
        total=total, limit=limit, offset=offset, items=items,
    )


class ActivityCounts(BaseModel):
    total_calls: int = 0
    accepted_calls: int = 0
    abandoned_calls: int = 0
    total_tickets: int = 0
    resolved_tickets: int = 0


class ActivityMetrics(ActivityCounts):
    average_answer_seconds: int | None = None
    average_duration_seconds: int | None = None
    average_wait_seconds: int | None = None


class DailyActivity(ActivityCounts):
    date: date
    hourly_calls: list[int] = Field(default_factory=list)


class DepartmentActivity(ActivityMetrics):
    department: str | None
    name: str


class OutcomeCount(BaseModel):
    outcome: CallOutcome
    count: int


class TicketProcessing(BaseModel):
    queued: int = 0
    in_progress: int = 0
    closed: int = 0
    average_seconds: int | None = None


class CompanyAnalytics(ActivityMetrics):
    from_date: date
    to_date: date
    departments: list[DepartmentProfile]
    daily: list[DailyActivity]
    by_department: list[DepartmentActivity]
    outcomes: list[OutcomeCount]
    ticket_processing: TicketProcessing


@router.get("/analytics")
def company_analytics(
    db: Database,
    from_date: date | None = None,
    to_date: date | None = None,
    department: Code | None = None,
    employee_id: Identifier | None = None,
    hourly: bool = False,
) -> CompanyAnalytics:
    end = to_date or local_day(operations.utc_now())
    if end == date.min or end == date.max or (from_date is None and end <= date.min + timedelta(days=6)):
        raise HTTPException(422, "Некорректная дата завершения периода")
    start = from_date or end - timedelta(days=6)
    if start > end or start == date.min or (end - start).days >= 366:
        raise HTTPException(422, "Укажите период от 1 до 366 дней")
    lower, upper = utc_key(period_start(start)), utc_key(period_start(end + timedelta(days=1)))

    answer_at = CallRecord.connected_at
    clock = CallRecord.started_at
    duration = case((
        CallRecord.status.in_(TERMINAL_CALLS) & elapsed_microseconds(clock, answer_at).is_not(None),
        elapsed_microseconds(answer_at, CallRecord.ended_at),
    ))
    call_source = select(CallRecord).select_from(CallRecord)
    call_filters = []
    ticket_filters = []
    if department is not None:
        call_filters.append(CallRecord.department == department)
        ticket_filters.append(TicketRecord.department == department)
    if employee_id is not None:
        own = first_acceptances(employee_id)
        conversations = completed_conversations(own, lower, upper, department)
        call_source = call_source.join(own, CallRecord.id == own.c.call_id).outerjoin(
            conversations, CallRecord.id == conversations.c.call_id,
        )
        ticket_filters.append(TicketRecord.assigned_employee_id == employee_id)
        clock = answer_at = own.c.accepted_at
        duration = conversations.c.duration

    answer = elapsed_microseconds(CallRecord.started_at, answer_at)
    call_day = day_bucket(clock)
    call_hour = cast(func.strftime("%H", func.substr(clock, 1, 19), MOSCOW_OFFSET), Integer) if hourly else None
    outcome = case((
        CallRecord.status.in_(TERMINAL_CALLS) & elapsed_microseconds(CallRecord.started_at, CallRecord.ended_at).is_not(None),
        CallRecord.outcome,
    ))
    group = [call_day, CallRecord.department, outcome]
    if call_hour is not None:
        group.append(call_hour)
    calls = db.execute(call_source.with_only_columns(
        *group, func.count(),
        func.count(case((CallRecord.status == CallStatus.ABANDONED, 1))),
        func.sum(answer), func.count(answer), func.sum(duration), func.count(duration),
    ).where(*call_filters, clock >= lower, clock < upper).group_by(*group))

    ticket_day = day_bucket(TicketRecord.created_at)
    wait = elapsed_microseconds(TicketRecord.queued_at, TicketRecord.started_at)
    closed = TicketRecord.status == TicketStatus.CLOSED
    valid_close = elapsed_microseconds(TicketRecord.created_at, TicketRecord.closed_at).is_not(None)
    processing = case((closed & valid_close & wait.is_not(None),
                       elapsed_microseconds(TicketRecord.started_at, TicketRecord.closed_at)))
    tickets = db.execute(select(
        ticket_day, TicketRecord.department, TicketRecord.status, func.count(),
        func.sum(wait), func.count(wait), func.sum(processing), func.count(processing),
    ).where(*ticket_filters, TicketRecord.created_at >= lower, TicketRecord.created_at < upper)
        .group_by(ticket_day, TicketRecord.department, TicketRecord.status))
    closure_day = day_bucket(TicketRecord.closed_at)
    resolved = db.execute(select(closure_day, TicketRecord.department, func.count()).where(
        *ticket_filters, closed, valid_close,
        TicketRecord.closed_at >= lower, TicketRecord.closed_at < upper,
    ).group_by(closure_day, TicketRecord.department))

    departments = [DepartmentProfile(code=code, name=name) for code, name in db.execute(
        select(DepartmentRecord.code, DepartmentRecord.name).order_by(DepartmentRecord.code),
    )]
    names = {item.code: item.name for item in departments}
    departments_in_report = {department: ActivityAccumulator()} if department else {
        item.code: ActivityAccumulator() for item in departments
    }
    daily = {start + timedelta(days=offset): ActivityAccumulator() for offset in range((end - start).days + 1)}
    hours = {day: [0] * 24 for day in daily} if hourly else {}
    company = ActivityAccumulator()
    outcomes: dict[CallOutcome, int] = {}
    for row in calls:
        day, code, result = row[:3]
        total, abandoned, answer_sum, answer_count, duration_sum, duration_count = row[len(group):]
        day = date.fromisoformat(day)
        if hourly:
            hours[day][row[3]] += total
        if result is not None:
            outcomes[result] = outcomes.get(result, 0) + total
        for bucket in (company, daily[day], departments_in_report.setdefault(code, ActivityAccumulator())):
            bucket.counts.total_calls += total
            bucket.counts.accepted_calls += answer_count
            bucket.counts.abandoned_calls += abandoned
            bucket.answer_micros += answer_sum or 0
            bucket.answer_count += answer_count
            bucket.duration_micros += duration_sum or 0
            bucket.duration_count += duration_count
    statuses = {status: 0 for status in TicketStatus}
    processing_sum = processing_count = 0
    for day, code, status, count, wait_sum, wait_count, elapsed, measured in tickets:
        statuses[status] += count
        processing_sum += elapsed or 0
        processing_count += measured
        for bucket in (company, daily[date.fromisoformat(day)], departments_in_report.setdefault(code, ActivityAccumulator())):
            bucket.counts.total_tickets += count
            bucket.wait_micros += wait_sum or 0
            bucket.wait_count += wait_count
    for day, code, count in resolved:
        for bucket in (company, daily[date.fromisoformat(day)], departments_in_report.setdefault(code, ActivityAccumulator())):
            bucket.counts.resolved_tickets += count

    departments.extend(DepartmentProfile(code=code, name=code) for code in sorted(
        code for code in departments_in_report if code is not None and code not in names
    ))

    return CompanyAnalytics(
        **company.metrics(), from_date=start, to_date=end, departments=departments,
        daily=[DailyActivity(date=day, hourly_calls=hours.get(day, []), **activity.counts.model_dump())
               for day, activity in daily.items()],
        by_department=[
            DepartmentActivity(department=code, name=names.get(code, code or "Без отдела"), **activity.metrics())
            for code, activity in departments_in_report.items()
        ],
        outcomes=[OutcomeCount(outcome=outcome, count=count) for outcome, count in sorted(outcomes.items())],
        ticket_processing=TicketProcessing(**statuses, average_seconds=average_seconds(processing_sum, processing_count)),
    )


class ActivityAccumulator:
    def __init__(self) -> None:
        self.counts = ActivityCounts()
        self.answer_micros = self.duration_micros = self.wait_micros = 0
        self.answer_count = self.duration_count = self.wait_count = 0

    def metrics(self) -> dict:
        return dict(
            **self.counts.model_dump(),
            average_answer_seconds=average_seconds(self.answer_micros, self.answer_count),
            average_duration_seconds=average_seconds(self.duration_micros, self.duration_count),
            average_wait_seconds=average_seconds(self.wait_micros, self.wait_count),
        )
