from datetime import UTC, date, datetime, time, timedelta, timezone

from sqlalchemy import case, cast, func, Integer, or_, select
from sqlalchemy.orm import Session

from app.core.contact_center.models import AssignmentRecord
from app.core.operations_models import CallRecord
from app.core.schemas import CallStatus


MOSCOW_OFFSET = "+3 hours"
MOSCOW = timezone(timedelta(hours=3))
TERMINAL_CALLS = (CallStatus.COMPLETED, CallStatus.ABANDONED, CallStatus.FAILED)


def local_day(value: datetime) -> date:
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return value.astimezone(MOSCOW).date()


def period_start(day: date) -> datetime:
    return datetime.combine(day, time.min, MOSCOW).astimezone(UTC).replace(tzinfo=None)


def utc_key(value: datetime) -> str:
    # Keep whole-second historical values and ORM values with fractions on the same boundary.
    return value.isoformat(sep=" ", timespec="microseconds").rstrip("0").rstrip(".")


def day_bucket(timestamp):
    return func.date(func.substr(timestamp, 1, 19), MOSCOW_OFFSET)


def elapsed_microseconds(start, end):
    def micros(timestamp):
        whole = func.unixepoch(func.substr(timestamp, 1, 19))
        fraction = cast(func.substr(func.substr(timestamp, 21).concat("000000"), 1, 6), Integer)
        return whole * 1_000_000 + fraction

    elapsed = micros(end) - micros(start)
    return case((elapsed >= 0, elapsed))


def average_seconds(total: int | None, count: int) -> int | None:
    if not count or total is None:
        return None
    divisor = count * 1_000_000
    return (total + divisor // 2) // divisor


def read_snapshot(db: Session) -> None:
    connection = db.connection()
    # sqlite3 can leave SELECT outside a transaction in legacy transaction mode.
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def first_acceptances(employee_id: str | None = None):
    accepted = select(
        AssignmentRecord.employee_id, AssignmentRecord.call_id,
        func.min(AssignmentRecord.accepted_at).label("accepted_at"),
    ).join(CallRecord, CallRecord.id == AssignmentRecord.call_id).where(
        elapsed_microseconds(CallRecord.started_at, AssignmentRecord.accepted_at).is_not(None),
    )
    if employee_id is not None:
        accepted = accepted.where(AssignmentRecord.employee_id == employee_id)
    return accepted.group_by(AssignmentRecord.employee_id, AssignmentRecord.call_id).subquery()


def connected_call_ids(employee_id: str):
    assignment = AssignmentRecord
    return select(assignment.call_id).join(CallRecord, CallRecord.id == assignment.call_id).where(
        assignment.employee_id == employee_id,
        elapsed_microseconds(CallRecord.started_at, assignment.accepted_at).is_not(None),
        elapsed_microseconds(assignment.accepted_at, assignment.connected_at).is_not(None),
        or_(elapsed_microseconds(assignment.connected_at, assignment.ended_at).is_not(None),
            assignment.ended_at.is_(None) & (assignment.state == "connected") & (CallRecord.status == CallStatus.ACTIVE)),
    ).distinct()


def completed_conversations(accepted, lower: str | None = None, upper: str | None = None, department: str | None = None):
    """Return the union duration of measured segments per employee and accepted call."""
    assignment = AssignmentRecord
    starts = assignment.connected_at
    ends = assignment.ended_at
    segments = select(
        assignment.employee_id, assignment.call_id, starts.label("start"), ends.label("end"),
        func.max(ends).over(
            partition_by=(assignment.employee_id, assignment.call_id),
            order_by=(starts, assignment.id), rows=(None, -1),
        ).label("previous_end"),
    ).join(accepted, (accepted.c.call_id == assignment.call_id) & (accepted.c.employee_id == assignment.employee_id))
    segments = segments.join(CallRecord, CallRecord.id == assignment.call_id).where(
        elapsed_microseconds(CallRecord.started_at, assignment.accepted_at).is_not(None),
        elapsed_microseconds(assignment.accepted_at, starts).is_not(None),
        elapsed_microseconds(starts, ends).is_not(None),
    )
    if lower is not None and upper is not None:
        segments = segments.where(accepted.c.accepted_at >= lower, accepted.c.accepted_at < upper)
    if department is not None:
        segments = segments.where(CallRecord.department == department)
    segments = segments.subquery()
    covered_from = case((segments.c.previous_end > segments.c.start, segments.c.previous_end), else_=segments.c.start)
    return select(
        segments.c.employee_id, segments.c.call_id,
        func.sum(func.coalesce(elapsed_microseconds(covered_from, segments.c.end), 0)).label("duration"),
    ).group_by(segments.c.employee_id, segments.c.call_id).subquery()


def line_seconds(db: Session, employee_id: str, start: datetime, end: datetime, now: datetime) -> int:
    cutoff = min(end, now)
    if cutoff <= start:
        return 0
    assignment = AssignmentRecord
    intervals = db.execute(select(assignment.connected_at, assignment.ended_at).join(
        CallRecord, CallRecord.id == assignment.call_id,
    ).where(
        assignment.employee_id == employee_id, assignment.connected_at < utc_key(cutoff),
        elapsed_microseconds(assignment.accepted_at, assignment.connected_at).is_not(None),
        elapsed_microseconds(CallRecord.started_at, assignment.accepted_at).is_not(None),
        or_(assignment.ended_at > utc_key(start),
            assignment.ended_at.is_(None) & (assignment.state == "connected") & (CallRecord.status == CallStatus.ACTIVE)),
    ).order_by(assignment.connected_at, assignment.id))
    total = timedelta()
    covered_until = start
    for connected, ended in intervals:
        left, right = max(connected, covered_until), min(ended or cutoff, cutoff)
        if right > left:
            total += right - left
            covered_until = right
    return total // timedelta(seconds=1)
