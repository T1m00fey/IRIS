import asyncio
import json
import logging
import os
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from starlette.concurrency import run_in_threadpool
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK, WebSocketException

from app.auth import COOKIE_NAME, find_session_user, utc_now
from app.core.contact_center import service
from app.core.contact_center.models import AssignmentRecord
from app.core.operations_models import CallRecord
from app.core.schemas import CallStatus
from app.database import SessionLocal


router = APIRouter()
logger = logging.getLogger(__name__)
AUDIO_FRAME_BYTES = 320
CONNECTED_EVENT = '{"type":"connected"}'
ASSIGNMENT_ID = re.compile(r"[0-9a-f]{32}")


def audio_upstream() -> str | None:
    try:
        upstream = urlsplit(os.getenv("IRIS_BROWSER_AUDIO_UPSTREAM", "").strip())
        scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(upstream.scheme)
        if (scheme and upstream.hostname and upstream.port != 0 and upstream.username is None
                and not upstream.query and not upstream.fragment and upstream.path in ("", "/")):
            return f"{scheme}://{upstream.netloc}"
    except ValueError:
        pass
    return None


def browser_audio_available() -> bool:
    return service.enabled() and bool(os.getenv("IRIS_VOICE_TOKEN") and audio_upstream())


def same_origin(websocket: WebSocket) -> bool:
    try:
        origin = urlsplit(websocket.headers.get("origin", ""))
        scheme = "https" if websocket.url.scheme == "wss" else "http"
        default_port = 443 if scheme == "https" else 80
        return (origin.scheme == scheme and origin.hostname == websocket.url.hostname
                and (origin.port or default_port) == (websocket.url.port or default_port)
                and not (origin.path or origin.query or origin.fragment) and origin.username is None
                and websocket.headers.get("sec-fetch-site") != "cross-site")
    except ValueError:
        return False


def authorized_call_id(assignment_id: str, session_token: str | None) -> str | None:
    with SessionLocal() as db:
        operator = find_session_user(db, session_token)
        if operator is None or operator.role != "operator" or operator.employee_id is None:
            return None
        return db.scalar(
            select(AssignmentRecord.call_id)
            .join(CallRecord, CallRecord.id == AssignmentRecord.call_id)
            .where(
                AssignmentRecord.id == assignment_id,
                AssignmentRecord.employee_id == operator.employee_id,
                AssignmentRecord.state.in_(("accepted", "connected")),
                (AssignmentRecord.expires_at.is_(None) | (AssignmentRecord.expires_at > utc_now())),
                CallRecord.status == CallStatus.ACTIVE,
            )
        )


class VoiceConnection(connect):
    def process_redirect(self, exc):
        # Keep the internal call ID and bearer token at the configured endpoint.
        return exc


async def relay_browser(websocket, upstream):
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return 1000
        frame = message.get("bytes")
        if frame is None or len(frame) != AUDIO_FRAME_BYTES:
            return 1003
        async with asyncio.timeout(3):
            await upstream.send(frame)


async def relay_voice(upstream, websocket):
    async for message in upstream:
        if isinstance(message, bytes) and len(message) == AUDIO_FRAME_BYTES:
            async with asyncio.timeout(3):
                await websocket.send_bytes(message)
        elif isinstance(message, str):
            try:
                event = json.loads(message)
            except ValueError:
                return 1011
            if event != {"type": "connected"}:
                return 1011
            async with asyncio.timeout(3):
                await websocket.send_text(CONNECTED_EVENT)
        else:
            return 1011
    return 1000


async def watch_assignment(assignment_id, session_token, call_id, websocket):
    while True:
        await asyncio.sleep(5)
        current = await run_in_threadpool(authorized_call_id, assignment_id, session_token)
        if current != call_id:
            return 1008
        async with asyncio.timeout(3):
            await websocket.send_text('{"type":"heartbeat"}')


@router.websocket("/iris-audio/{assignment_id}")
async def operator_audio(websocket: WebSocket, assignment_id: str):
    upstream = audio_upstream()
    token = os.getenv("IRIS_VOICE_TOKEN")
    if (not service.enabled() or not upstream or not token or not ASSIGNMENT_ID.fullmatch(assignment_id)
            or not same_origin(websocket)):
        await websocket.close(code=1008)
        return
    session_token = websocket.cookies.get(COOKIE_NAME)
    try:
        call_id = await run_in_threadpool(authorized_call_id, assignment_id, session_token)
    except OperationalError:
        await websocket.accept()
        await websocket.close(code=1013)
        return
    if call_id is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    close_code = 1013
    try:
        async with VoiceConnection(
            f"{upstream}/iris-audio/{assignment_id}",
            additional_headers={"Authorization": f"Bearer {token}", "X-IRIS-Call-ID": call_id},
            compression=None, proxy=None, open_timeout=5, close_timeout=2,
            max_size=AUDIO_FRAME_BYTES, max_queue=8, ping_interval=10, ping_timeout=5,
        ) as voice:
            tasks = [
                asyncio.create_task(relay_browser(websocket, voice)),
                asyncio.create_task(relay_voice(voice, websocket)),
                asyncio.create_task(watch_assignment(assignment_id, session_token, call_id, websocket)),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                close_code = max(task.result() for task in done)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (WebSocketDisconnect, ConnectionClosedOK):
        close_code = 1000
    except ConnectionClosed:
        close_code = 1011
    except (OSError, TimeoutError, OperationalError, WebSocketException) as error:
        logger.warning("Browser audio relay unavailable assignment=%s reason=%s", assignment_id, type(error).__name__)
    finally:
        try:
            await websocket.close(code=close_code)
        except (OSError, RuntimeError, WebSocketDisconnect):
            # The peer can close before the two relay tasks are cancelled.
            pass
