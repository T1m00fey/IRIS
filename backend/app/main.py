import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.exc import OperationalError

from app.api.analytics import router as analytics_router
from app.api.audit import router as audit_router
from app.api.contact_center import router as contact_center_router
from app.api.contact_center_voice import router as voice_router
from app.api.customers import router as customers_router
from app.api.manager import router as manager_router
from app.api.operations import active_sse_stream_count, router as operations_router
from app.api.operator import router as operator_router
from app.api.operator_audio import router as operator_audio_router
from app.auth import demo_enabled, require_manager
from app.auth.credentials import seed_auth
from app.auth.router import router as auth_router
from app.core.contact_center import service
from app.core.contact_center.initialize import add_default_departments, run_migrations
from app.core.crm_seed import seed_crm
from app.core.operations_seed import seed_operations
from app.database import DATABASE_PATH, SessionLocal
from app.observability import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
    configure_logging,
    health_report,
    render_metrics,
    request_id_ctx,
    route_label,
)


configure_logging()
logger = logging.getLogger(__name__)
_STARTED_AT = monotonic()


def dispatch_pending_calls() -> None:
    with service.transaction() as db:
        service.dispatch(db)


async def run_dispatcher() -> None:
    while True:
        try:
            await asyncio.to_thread(dispatch_pending_calls)
        except OperationalError:
            logger.exception("Не удалось обновить назначения Contact Center")
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if service.enabled():
        service.timeout("IRIS_ASSIGNMENT_TIMEOUT_SECONDS", 15)
        service.timeout("IRIS_CONNECTION_TIMEOUT_SECONDS", 30)
    new_database = DATABASE_PATH == ":memory:" or not Path(DATABASE_PATH).exists()
    run_migrations()
    with SessionLocal.begin() as session:
        if service.enabled() and not new_database:
            add_default_departments(session, specializations_only=True)
        if demo_enabled():
            seed_crm(session)
            seed_operations(session)
        seed_auth(session)
    if service.enabled():
        with service.transaction() as session:
            service.release_legacy_wrap_up(session)
    dispatcher = asyncio.create_task(run_dispatcher()) if service.enabled() else None
    try:
        yield
    finally:
        if dispatcher is not None:
            dispatcher.cancel()
            with suppress(asyncio.CancelledError):
                await dispatcher


def docs_exposed() -> bool:
    flag = os.getenv("IRIS_EXPOSE_DOCS")
    if flag is not None:
        return flag == "1"
    return demo_enabled()


_DOCS_ENABLED = docs_exposed()

app = FastAPI(
    title="IRIS API",
    version="0.2.1",
    description=(
        "Единый API CRM и Contact Center Core. Кабинеты используют сессию IRIS и SSE. "
        "Сервисные вызовы Voice используют отдельный Bearer-токен."
    ),
    docs_url="/api/docs" if _DOCS_ENABLED else None,
    openapi_url="/api/openapi.json" if _DOCS_ENABLED else None,
    redoc_url="/api/redoc" if _DOCS_ENABLED else None,
    swagger_ui_oauth2_redirect_url="/api/docs/oauth2-redirect" if _DOCS_ENABLED else None,
    lifespan=lifespan,
)


@app.middleware("http")
async def observability_and_security_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid4().hex[:12]
    token = request_id_ctx.set(request_id)
    started = monotonic()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
    finally:
        duration = max(0.0, monotonic() - started)
        label = route_label(request)
        HTTP_REQUESTS_TOTAL.labels(request.method, label, str(status_code)).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(request.method, label).observe(duration)
        if label not in ("/metrics", "/health", "/health/ready"):
            logger.info(
                "http_request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": status_code,
                    "duration_ms": round(duration * 1000, 2),
                },
            )
        request_id_ctx.reset(token)

    response.headers.setdefault("X-Request-ID", request_id)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


manager_access = {
    "dependencies": [Depends(require_manager)],
    "responses": {
        401: {"description": "Требуется вход"},
        403: {"description": "Требуются права руководителя"},
    },
}
app.include_router(auth_router)
app.include_router(audit_router)
app.include_router(analytics_router, **manager_access)
app.include_router(customers_router, **manager_access)
app.include_router(manager_router, **manager_access)
app.include_router(operations_router, **manager_access)
app.include_router(operator_router)
app.include_router(operator_audio_router)
if service.enabled():
    app.include_router(contact_center_router)
    app.include_router(voice_router)


@app.get("/health", tags=["system"])
def health() -> JSONResponse:
    status_code, body = health_report(SessionLocal, _STARTED_AT, app.version)
    return JSONResponse(content=body, status_code=status_code)


@app.get("/health/ready", tags=["system"])
def health_ready() -> JSONResponse:
    status_code, body = health_report(SessionLocal, _STARTED_AT, app.version)
    return JSONResponse(content=body, status_code=status_code)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    payload, content_type = render_metrics(SessionLocal, active_sse_stream_count)
    return Response(content=payload, media_type=content_type)


if _DOCS_ENABLED:
    @app.get("/docs", include_in_schema=False)
    def docs_redirect():
        return RedirectResponse("/api/docs")

    @app.get("/openapi.json", include_in_schema=False)
    def legacy_openapi():
        return app.openapi()
