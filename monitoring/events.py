"""Structured events with a fixed schema and no free-text fields."""

import hmac
import json
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID


class Component(StrEnum):
    CORE = "core"
    VOICE = "voice"
    CONTACT_CENTER = "contact_center"
    OPERATOR_AUDIO = "operator_audio"
    MONITORING = "monitoring"


class Event(StrEnum):
    HTTP_REQUEST = "http_request"
    CALL_STARTED = "call_started"
    CALL_ENDED = "call_ended"
    QUEUE_ENTERED = "queue_entered"
    OPERATOR_CONNECT = "operator_connect"
    INTEGRATION_CHECK = "integration_check"
    RUNTIME = "runtime"


class Result(StrEnum):
    OK = "ok"
    FAILED = "failed"
    TIMEOUT = "timeout"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"


class Dependency(StrEnum):
    CORE = "core"
    ASTERISK_ARI = "asterisk_ari"
    SIP_TRUNK = "sip_trunk"
    YANDEX_REALTIME = "yandex_realtime"
    OPERATOR_AUDIO = "operator_audio"


request_id: ContextVar[UUID | None] = ContextVar("iris_request_id", default=None)
LEVELS = {logging.DEBUG: "debug", logging.INFO: "info", logging.WARNING: "warning",
          logging.ERROR: "error", logging.CRITICAL: "critical"}
CALL_ID = re.compile(r"call_[0-9a-f]{64}", re.ASCII)


class CallCorrelation:
    def __init__(self, key: bytes):
        if len(key) < 32:
            raise ValueError("Call correlation key must have at least 32 bytes")
        self.key = key

    def reference(self, call_id: str) -> UUID | None:
        if not CALL_ID.fullmatch(call_id):
            return None
        digest = hmac.digest(self.key, b"iris-call-v1:" + call_id.encode("ascii"), "sha256")
        return UUID(bytes=digest[:16], version=4)


class SafeJsonFormatter(logging.Formatter):
    def __init__(self, component: Component):
        super().__init__()
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        fields = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": LEVELS.get(record.levelno, "info"),
            "component": self.component.value,
            "event": Event.RUNTIME.value,
        }
        event = getattr(record, "iris_event", None)
        if isinstance(event, Event):
            fields["event"] = event.value
            result = getattr(record, "iris_result", None)
            if isinstance(result, Result):
                fields["result"] = result.value
            status = getattr(record, "iris_status", None)
            if type(status) is int and 100 <= status <= 599:
                fields["status"] = status
            elapsed = getattr(record, "iris_duration_ms", None)
            if type(elapsed) is int and 0 <= elapsed <= 86_400_000:
                fields["duration_ms"] = elapsed
            correlation = getattr(record, "iris_call_ref", None)
            if isinstance(correlation, UUID):
                fields["call_ref"] = correlation.hex
            dependency = getattr(record, "iris_dependency", None)
            if isinstance(dependency, Dependency):
                fields["integration"] = dependency.value
        identifier = getattr(record, "iris_request_id", None)
        if isinstance(identifier, UUID):
            fields["request_id"] = identifier.hex
        return json.dumps(fields, separators=(",", ":"))


def configure_logging(component: Component) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(SafeJsonFormatter(component))
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    logging.getLogger("iris.telemetry").setLevel(logging.INFO)


def emit(event: Event, result: Result, *, status: int | None = None,
         duration_ms: int | None = None, call_ref: UUID | None = None,
         dependency: Dependency | None = None) -> None:
    level = logging.INFO if result in (Result.OK, Result.REJECTED) else logging.WARNING
    logging.getLogger("iris.telemetry").log(level, "", extra={
        "iris_event": event, "iris_result": result, "iris_status": status,
        "iris_duration_ms": duration_ms, "iris_call_ref": call_ref,
        "iris_dependency": dependency, "iris_request_id": request_id.get(),
    })
