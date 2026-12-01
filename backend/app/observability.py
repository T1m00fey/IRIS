from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import os
import sys
from time import monotonic
from typing import Callable

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select, text

from app.core.contact_center.initialize import migration_status
from app.core.contact_center.models import QueueRecord
from app.core.operations_models import CallRecord, TicketRecord
from app.core.schemas import CallStatus, TicketStatus

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)

HTTP_REQUESTS_TOTAL = Counter(
    "iris_http_requests_total",
    "Total HTTP requests processed by IRIS API",
    ["method", "path", "status"],
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "iris_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
DB_UP = Gauge("iris_db_up", "Database connectivity status (1=up, 0=down)")
ACTIVE_CALLS = Gauge("iris_active_calls", "Number of active calls")
QUEUED_CALLS = Gauge("iris_queued_calls", "Number of calls waiting in live queue")
OPEN_TICKETS = Gauge("iris_open_tickets", "Number of open tickets")
ACTIVE_SSE_STREAMS = Gauge("iris_active_sse_streams", "Number of active SSE event streams")


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON for centralized log collection."""

    _STANDARD_ATTRS = frozenset({
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "module", "msecs",
        "message", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "thread", "threadName", "taskName",
    })

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        req_id = request_id_ctx.get()
        if req_id is not None:
            payload["request_id"] = req_id
        for key, value in record.__dict__.items():
            if key not in self._STANDARD_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    level_name = os.getenv("IRIS_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    log_format = os.getenv("IRIS_LOG_FORMAT", "json").lower()

    handler = logging.StreamHandler(sys.stdout)
    if log_format == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


def route_label(request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else request.url.path


def collect_live_metrics(session_factory, active_sse_count_fn: Callable[[], int]) -> None:
    ACTIVE_SSE_STREAMS.set(active_sse_count_fn())
    try:
        with session_factory() as db:
            db.execute(text("SELECT 1"))
            DB_UP.set(1)
            ACTIVE_CALLS.set(
                db.scalar(select(func.count()).select_from(CallRecord).where(CallRecord.status == CallStatus.ACTIVE)) or 0
            )
            QUEUED_CALLS.set(
                db.scalar(
                    select(func.count()).select_from(QueueRecord).where(QueueRecord.state == "waiting")
                ) or 0
            )
            OPEN_TICKETS.set(
                db.scalar(
                    select(func.count())
                    .select_from(TicketRecord)
                    .where(TicketRecord.status.in_([TicketStatus.QUEUED, TicketStatus.IN_PROGRESS]))
                ) or 0
            )
    except Exception:
        DB_UP.set(0)


def render_metrics(session_factory, active_sse_count_fn: Callable[[], int]) -> tuple[bytes, str]:
    collect_live_metrics(session_factory, active_sse_count_fn)
    return generate_latest(), CONTENT_TYPE_LATEST


def health_report(session_factory, started_at: float, version: str) -> tuple[int, dict[str, object]]:
    db_ok = True
    try:
        with session_factory() as db:
            db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    mig = {"current": None, "head": None, "up_to_date": False}
    if db_ok:
        try:
            mig = migration_status()
        except Exception:
            pass

    ready = db_ok and bool(mig.get("up_to_date"))
    status_code = 200 if ready else 503
    body: dict[str, object] = {
        "status": "ok" if ready else "degraded",
        "version": version,
        "uptime_seconds": round(max(0.0, monotonic() - started_at), 3),
        "checks": {
            "database": "ok" if db_ok else "error",
            "migrations": "head" if mig.get("up_to_date") else f"pending:{mig.get('current')}",
        },
    }
    return status_code, body
