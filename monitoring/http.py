"""Measure HTTP response headers, including streaming responses such as SSE."""

from time import perf_counter
from uuid import uuid4

from prometheus_client import Counter, Histogram

from .events import CallCorrelation, Event, Result, emit, request_id


METHODS = frozenset(("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"))


class HttpMetrics:
    def __init__(self, app, registry, correlation: CallCorrelation | None = None):
        self.app = app
        self.correlation = correlation
        self.requests = Counter(
            "iris_http_requests_total", "HTTP responses, including failures before headers",
            ("method", "route", "status_class"), registry=registry,
        )
        self.duration = Histogram(
            "iris_http_request_duration_seconds", "Time to HTTP response headers",
            ("method", "route", "status_class"), registry=registry,
            buckets=(.01, .025, .05, .1, .25, .5, 1, 2, 5, 10),
        )
        self.stream_errors = Counter(
            "iris_http_response_errors_total", "Unhandled errors after HTTP response headers",
            ("method", "route"), registry=registry,
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        token = request_id.set(uuid4())
        method = scope["method"] if scope["method"] in METHODS else "OTHER"
        status = None

        def route_template():
            return getattr(scope.get("route"), "path", "unmatched")

        def observe(code):
            route = route_template()
            status_class = f"{code // 100}xx"
            seconds = perf_counter() - started
            self.requests.labels(method, route, "5xx")
            self.stream_errors.labels(method, route)
            self.requests.labels(method, route, status_class).inc()
            self.duration.labels(method, route, status_class).observe(seconds)
            if route == "/health" and code < 400:
                return
            result = Result.FAILED if code >= 500 else (Result.REJECTED if code >= 400 else Result.OK)
            call_ref = None
            if self.correlation and 200 <= code < 300:
                call_id = scope.get("path_params", {}).get("call_id")
                if isinstance(call_id, str):
                    call_ref = self.correlation.reference(call_id)
            emit(Event.HTTP_REQUEST, result, status=code, duration_ms=int(seconds * 1000), call_ref=call_ref)

        async def send_response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                observe(status)
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        except Exception:
            if status is None:
                observe(500)
            elif status < 500:
                self.stream_errors.labels(method, route_template()).inc()
                emit(Event.HTTP_REQUEST, Result.FAILED, status=status)
            raise
        finally:
            request_id.reset(token)
