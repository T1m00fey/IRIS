from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import and_, case, func, or_, select

from app.api.contact_center import Database
from app.api.operator import local_day, utc_start
from app.core import operations
from app.core.analytics_export import EXPORTERS, KPI_FIELDS, ExportFormat, ExportReport
from app.core.contact_center import service
from app.core.contact_center.models import AssignmentRecord, QueueRecord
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
    average_processing_seconds: int | None = None


class EmployeeActivity(BaseModel):
    id: str
    full_name: str
    department: str
    accepted_calls: int
    average_duration_seconds: int | None
    resolved_tickets: int


class PeriodComparison(BaseModel):
    from_date: date
    to_date: date
    previous: dict[str, int | None]
    change: dict[str, float | None]


class CompanyAnalytics(ActivityMetrics):
    from_date: date
    to_date: date
    departments: list[DepartmentProfile]
    daily: list[DailyActivity]
    by_department: list[DepartmentActivity]
    outcomes: list[OutcomeCount]
    ticket_processing: TicketProcessing
    employees: list[EmployeeActivity]
    comparison: PeriodComparison | None = None


@dataclass(frozen=True)
class AnalyticsFilters:
    from_date: date | None = None
    to_date: date | None = None
    department: Code | None = None
    employee_id: Identifier | None = None


ReportFilters = Annotated[AnalyticsFilters, Depends()]


def elapsed_days(start, end):
    return case((end >= start, func.julianday(end) - func.julianday(start)))


def average_seconds(days: float | None, count: int) -> int | None:
    return round((days or 0) * 86400 / count) if count else None


def accepted_assignments(call_filters, employee_id):
    query = select(
        AssignmentRecord.call_id,
        AssignmentRecord.employee_id,
        func.min(AssignmentRecord.accepted_at).label("accepted_at"),
        func.sum(elapsed_days(AssignmentRecord.connected_at, AssignmentRecord.ended_at)).label("duration"),
    ).join(CallRecord, CallRecord.id == AssignmentRecord.call_id).where(
        *call_filters, AssignmentRecord.accepted_at.is_not(None),
    )
    if employee_id is not None:
        query = query.where(AssignmentRecord.employee_id == employee_id)
    return query.group_by(AssignmentRecord.call_id, AssignmentRecord.employee_id).cte()


def employee_activity(db, assignments, closures, employee_id):
    calls = select(
        assignments.c.employee_id,
        func.count().label("accepted"),
        func.sum(assignments.c.duration).label("duration_days"),
        func.count(assignments.c.duration).label("duration_count"),
    ).group_by(assignments.c.employee_id).subquery()
    resolved = select(
        closures.c.assigned_employee_id,
        func.count().label("resolved"),
    ).group_by(closures.c.assigned_employee_id).subquery()
    query = select(
        EmployeeRecord, calls.c.accepted, calls.c.duration_days, calls.c.duration_count, resolved.c.resolved,
    ).outerjoin(calls, calls.c.employee_id == EmployeeRecord.id).outerjoin(
        resolved, resolved.c.assigned_employee_id == EmployeeRecord.id,
    )
    if employee_id is not None:
        query = query.where(EmployeeRecord.id == employee_id)
    else:
        query = query.where(or_(calls.c.accepted.is_not(None), resolved.c.resolved.is_not(None)))
    rows = [EmployeeActivity(
        id=person.id, full_name=person.full_name, department=person.department,
        accepted_calls=accepted or 0, average_duration_seconds=average_seconds(days, count or 0),
        resolved_tickets=closed or 0,
    ) for person, accepted, days, count, closed in db.execute(query)]
    return sorted(rows, key=lambda row: (
        -row.accepted_calls, -row.resolved_tickets, row.full_name.casefold().replace("ё", "е"), row.id,
    ))


@router.get("/analytics")
def company_analytics(db: Database, filters: ReportFilters, compare: bool = False) -> CompanyAnalytics:
    report = build_company_analytics(db, filters)
    if compare:
        report.comparison = compare_periods(db, filters, report)
    return report


def compare_periods(db: Database, filters: AnalyticsFilters, report: CompanyAnalytics) -> PeriodComparison | None:
    previous_end = report.from_date - timedelta(days=1)
    days = (report.to_date - report.from_date).days
    if previous_end.toordinal() <= max(days + 1, 7):
        return None
    previous = build_company_analytics(
        db, replace(filters, from_date=previous_end - timedelta(days=days), to_date=previous_end),
        include_employees=False,
    )
    if not previous.total_calls:
        return None
    values = {key: getattr(previous, key) for key, _ in KPI_FIELDS}
    changes = {}
    for key, before in values.items():
        current = getattr(report, key)
        changes[key] = (current - before) / before if before and current is not None else None
    return PeriodComparison(from_date=previous.from_date, to_date=previous.to_date, previous=values, change=changes)


@router.get(
    "/analytics/export/{format}",
    response_class=Response,
    responses={200: {
        "description": "Файл отчёта",
        "content": {media_type: {"schema": {"type": "string", "format": "binary"}}
                    for media_type, _ in EXPORTERS.values()},
        "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
    }},
)
def export_analytics(db: Database, filters: ReportFilters, format: ExportFormat) -> Response:
    report = company_analytics(db, filters, compare=True)
    department = report.by_department[0].name if filters.department else "Все отделы"
    employee = report.employees[0].full_name if filters.employee_id and report.employees else filters.employee_id
    export = ExportReport(report, department, employee or "Все сотрудники")
    media_type, render = EXPORTERS[format]
    filename = f"iris-analytics-{report.from_date}-{report.to_date}.{format}"
    return Response(render(export), media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store",
    })


def build_company_analytics(db: Database, filters: AnalyticsFilters, *, include_employees=True) -> CompanyAnalytics:
    department, employee_id = filters.department, filters.employee_id
    end = filters.to_date or local_day(operations.utc_now())
    if end <= date.min + timedelta(days=6) or end == date.max:
        raise HTTPException(422, "Некорректная дата завершения периода")
    start = filters.from_date or end - timedelta(days=6)
    if start > end or start == date.min or (end - start).days >= 366:
        raise HTTPException(422, "Укажите период от 1 до 366 дней")
    lower, upper = utc_start(start), utc_start(end + timedelta(days=1))

    answer_at = CallRecord.connected_at
    answered = CallRecord.connected_at.is_not(None)
    duration = elapsed_days(CallRecord.connected_at, CallRecord.ended_at)
    call_filters = [CallRecord.started_at >= lower, CallRecord.started_at < upper]
    ticket_filters = []
    if department is not None:
        call_filters.append(CallRecord.department == department)
        ticket_filters.append(TicketRecord.department == department)
    assignments = accepted_assignments(call_filters, employee_id)
    if employee_id is not None:
        call_filters.append(CallRecord.id == assignments.c.call_id)
        ticket_filters.append(TicketRecord.assigned_employee_id == employee_id)
        answer_at = assignments.c.accepted_at
        answered = assignments.c.accepted_at.is_not(None)
        duration = assignments.c.duration

    answer = elapsed_days(CallRecord.started_at, answer_at)
    call_day = func.date(CallRecord.started_at, "+3 hours")
    calls = db.execute(select(
        call_day, CallRecord.department, CallRecord.outcome, func.count(), func.count(case((answered, 1))),
        func.count(case((CallRecord.status == CallStatus.ABANDONED, 1))),
        func.sum(answer), func.count(answer), func.sum(duration), func.count(duration),
    ).where(*call_filters).group_by(call_day, CallRecord.department, CallRecord.outcome))

    ticket_day = func.date(TicketRecord.created_at, "+3 hours")
    wait = elapsed_days(TicketRecord.queued_at, TicketRecord.started_at)
    processing = elapsed_days(TicketRecord.started_at, TicketRecord.closed_at)
    tickets = db.execute(select(
        ticket_day, TicketRecord.department, TicketRecord.status, func.count(),
        func.sum(wait), func.count(wait), func.sum(processing), func.count(processing),
    ).where(*ticket_filters, TicketRecord.created_at >= lower, TicketRecord.created_at < upper)
        .group_by(ticket_day, TicketRecord.department, TicketRecord.status))
    closures = select(
        func.date(TicketRecord.closed_at, "+3 hours").label("day"),
        TicketRecord.department, TicketRecord.assigned_employee_id,
    ).where(
        *ticket_filters, TicketRecord.status == TicketStatus.CLOSED,
        TicketRecord.closed_at >= lower, TicketRecord.closed_at < upper,
    ).cte()
    resolved = db.execute(select(closures.c.day, closures.c.department, func.count())
                          .group_by(closures.c.day, closures.c.department))

    departments = service.list_departments(db)
    names = {item.code: item.name for item in departments}
    departments_in_report = {department: ActivityAccumulator()} if department else {
        item.code: ActivityAccumulator() for item in departments
    }
    daily = {start + timedelta(days=offset): ActivityAccumulator() for offset in range((end - start).days + 1)}
    company = ActivityAccumulator()
    outcomes: dict[CallOutcome, int] = {}
    for day, code, outcome, total, accepted, abandoned, answer_sum, answer_count, duration_sum, duration_count in calls:
        outcomes[outcome] = outcomes.get(outcome, 0) + total
        for bucket in (company, daily[date.fromisoformat(day)], departments_in_report.setdefault(code, ActivityAccumulator())):
            bucket.counts.total_calls += total
            bucket.counts.accepted_calls += accepted
            bucket.counts.abandoned_calls += abandoned
            bucket.answer_days += answer_sum or 0
            bucket.answer_count += answer_count
            bucket.duration_days += duration_sum or 0
            bucket.duration_count += duration_count
    ticket_counts = dict.fromkeys(TicketStatus, 0)
    processing_days, processing_count = 0.0, 0
    for day, code, status, count, wait_sum, wait_count, processing_sum, measured in tickets:
        if status in ticket_counts:
            ticket_counts[status] += count
        if status == TicketStatus.CLOSED:
            processing_days += processing_sum or 0
            processing_count += measured
        for bucket in (company, daily[date.fromisoformat(day)], departments_in_report.setdefault(code, ActivityAccumulator())):
            bucket.counts.total_tickets += count
            bucket.wait_days += wait_sum or 0
            bucket.wait_count += wait_count
    for day, code, count in resolved:
        for bucket in (company, daily[date.fromisoformat(day)], departments_in_report.setdefault(code, ActivityAccumulator())):
            bucket.counts.resolved_tickets += count

    return CompanyAnalytics(
        **company.metrics(), from_date=start, to_date=end, departments=departments,
        daily=[DailyActivity(date=day, **activity.counts.model_dump()) for day, activity in daily.items()],
        by_department=[
            DepartmentActivity(department=code, name=names.get(code, code or "Без отдела"), **activity.metrics())
            for code, activity in departments_in_report.items()
        ],
        outcomes=[OutcomeCount(outcome=outcome, count=count) for outcome, count in sorted(outcomes.items())],
        ticket_processing=TicketProcessing(
            **ticket_counts, average_processing_seconds=average_seconds(processing_days, processing_count),
        ),
        employees=employee_activity(db, assignments, closures, employee_id) if include_employees else [],
    )


class ActivityAccumulator:
    def __init__(self) -> None:
        self.counts = ActivityCounts()
        self.answer_days = self.duration_days = self.wait_days = 0.0
        self.answer_count = self.duration_count = self.wait_count = 0

    def metrics(self) -> dict:
        return dict(
            **self.counts.model_dump(),
            average_answer_seconds=average_seconds(self.answer_days, self.answer_count),
            average_duration_seconds=average_seconds(self.duration_days, self.duration_count),
            average_wait_seconds=average_seconds(self.wait_days, self.wait_count),
        )
