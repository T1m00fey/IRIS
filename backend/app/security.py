import asyncio
import logging
from collections.abc import Callable, Hashable
from contextlib import contextmanager
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class WindowLimit:
    def __init__(self, count: int, seconds: int, *, max_keys: int):
        self.count = count
        self.seconds = seconds
        self.max_keys = max_keys
        self.entries: dict[Hashable, tuple[float, int]] = {}
        self.lock = Lock()
        self.next_cleanup = 0.0

    def take(self, key: Hashable) -> bool:
        with self.lock:
            now = monotonic()
            if now >= self.next_cleanup:
                self.entries = {key: item for key, item in self.entries.items() if item[0] > now}
                self.next_cleanup = now + min(5, self.seconds)
            expires, count = self.entries.get(key, (0, 0))
            if expires <= now:
                if key not in self.entries and len(self.entries) >= self.max_keys:
                    return False
                expires, count = now + self.seconds, 0
            if count >= self.count:
                return False
            self.entries[key] = expires, count + 1
            return True


class ConnectionLimit:
    def __init__(self, per_key: int, total: int):
        self.per_key = per_key
        self.total = total
        self.active: dict[Hashable, int] = {}
        self.lock = Lock()

    @contextmanager
    def slot(self, key: Hashable):
        with self.lock:
            count = self.active.get(key, 0)
            acquired = count < self.per_key and sum(self.active.values()) < self.total
            if acquired:
                self.active[key] = count + 1
        try:
            yield acquired
        finally:
            if acquired:
                with self.lock:
                    self.active[key] -= 1
                    if not self.active[key]:
                        del self.active[key]


MAX_BODY_BYTES = 128 * 1024


class SecurityMiddleware:
    def __init__(self, app: ASGIApp, *, admit_login: Callable[[str], None]):
        self.app = app
        self.admit_login = admit_login
        self.clients = WindowLimit(600, 60, max_keys=8192)
        self.voice = WindowLimit(2400, 60, max_keys=8192)
        self.total = WindowLimit(6000, 60, max_keys=1)
        self.http = ConnectionLimit(64, 128)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        peer = request.client.host if request.client else "unknown"
        limiter = self.voice if request.url.path.startswith("/api/v1/voice/") else self.clients

        async def secured_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        async def reject(status: int, detail: str, headers=None):
            await JSONResponse({"detail": detail}, status, headers=headers)(scope, receive, secured_send)

        try:
            with self.http.slot(peer) as available:
                if not available or not limiter.take(peer) or not self.total.take("api"):
                    await reject(429, "Лимит запросов исчерпан", {"Retry-After": "60"})
                    return
                if request.method == "POST" and request.url.path.rstrip("/") == "/api/v1/auth/login":
                    try:
                        self.admit_login(peer)
                    except HTTPException as error:
                        await reject(error.status_code, error.detail, error.headers)
                        return
                if request.method not in {"GET", "HEAD", "OPTIONS"}:
                    chunks = bytearray()
                    try:
                        async with asyncio.timeout(5):
                            async for chunk in request.stream():
                                if len(chunks) + len(chunk) > MAX_BODY_BYTES:
                                    await reject(413, "Слишком большой запрос")
                                    return
                                chunks.extend(chunk)
                    except TimeoutError:
                        await reject(408, "Истекло время ожидания тела запроса")
                        return

                    # Downstream reads the buffered body once.
                    async def buffered_receive():
                        nonlocal chunks
                        if chunks is None:
                            return await receive()
                        body = bytes(chunks)
                        chunks = None
                        return {"type": "http.request", "body": body, "more_body": False}

                    await self.app(scope, buffered_receive, secured_send)
                else:
                    await self.app(scope, receive, secured_send)
        except ClientDisconnect:
            return


def origin_matches(origin: str, scheme: str, hostname: str | None, port: int | None) -> bool:
    try:
        value = urlsplit(origin)
        default_port = 443 if scheme == "https" else 80
        return (value.scheme == scheme and hostname is not None and value.hostname == hostname
                and (value.port if value.port is not None else default_port) == (port if port is not None else default_port)
                and not (value.path or value.query or value.fragment) and value.username is None)
    except ValueError:
        return False


class AccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            # Uvicorn normally includes the query string, which can contain CRM search terms.
            resource = str(target).split("?", 1)[0].split("/")
            safe_path = "/".join(resource[:4]) if resource[:3] == ["", "api", "v1"] else "/"
            if safe_path not in {
                "/api/v1/auth", "/api/v1/calls", "/api/v1/tickets", "/api/v1/customers", "/api/v1/voice",
                "/api/v1/contact-center", "/api/v1/operator", "/api/v1/manager", "/api/v1/analytics",
                "/api/v1/events", "/api/v1/employees", "/api/v1/dashboard",
            }:
                safe_path = "/"
            record.args = (client, method, safe_path, version, status)
        return True
