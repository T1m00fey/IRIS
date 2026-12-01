import asyncio
import json
import os
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK, WebSocketException

from app.auth import COOKIE_NAME, find_session_user, utc_now
from app.core.contact_center import service
from app.core.contact_center.models import AssignmentRecord
from app.core.operations_models import CallRecord
from app.core.schemas import CallStatus
from app.database import SessionLocal
from app.security import ConnectionLimit, WindowLimit, origin_matches


router = APIRouter()
AUDIO_FRAME_BYTES = 320
CONNECTED_EVENT = '{"type":"connected"}'
ASSIGNMENT_ID = re.compile(r"[0-9a-f]{32}")
audio_connections = ConnectionLimit(1, 64)
audio_handshakes = WindowLimit(120, 60, max_keys=4096)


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
        scheme = "https" if websocket.url.scheme == "wss" else "http"
        return websocket.headers.get("sec-fetch-site") != "cross-site" and origin_matches(
            websocket.headers.get("origin", ""), scheme, websocket.url.hostname, websocket.url.port,
        )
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
    frame_limit = WindowLimit(150, 1, max_keys=1)
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return 1000
        frame = message.get("bytes")
        if frame is None or len(frame) != AUDIO_FRAME_BYTES:
            return 1003
        if not frame_limit.take("audio"):
            return 1008
        await upstream.send(frame)


async def relay_voice(upstream, websocket):
    async for message in upstream:
        if isinstance(message, bytes) and len(message) == AUDIO_FRAME_BYTES:
            await websocket.send_bytes(message)
        elif isinstance(message, str):
            try:
                event = json.loads(message)
            except ValueError:
                return 1011
            if event != {"type": "connected"}:
                return 1011
            await websocket.send_text(CONNECTED_EVENT)
        else:
            return 1011
    return 1000


async def watch_assignment(assignment_id, session_token, call_id):
    while True:
        await asyncio.sleep(5)
        current = await run_in_threadpool(authorized_call_id, assignment_id, session_token)
        if current != call_id:
            return 1008


@router.websocket("/iris-audio/{assignment_id}")
async def operator_audio(websocket: WebSocket, assignment_id: str):
    upstream = audio_upstream()
    token = os.getenv("IRIS_VOICE_TOKEN")
    peer = websocket.client.host if websocket.client else "unknown"
    if (not audio_handshakes.take(peer) or not service.enabled() or not upstream or not token
            or not ASSIGNMENT_ID.fullmatch(assignment_id)
            or not same_origin(websocket)):
        await websocket.close(code=1008)
        return
    session_token = websocket.cookies.get(COOKIE_NAME)
    call_id = await run_in_threadpool(authorized_call_id, assignment_id, session_token)
    if call_id is None:
        await websocket.close(code=1008)
        return

    with audio_connections.slot(assignment_id) as available:
        if not available:
            await websocket.close(code=1013)
            return
        await proxy_audio(websocket, upstream, token, assignment_id, call_id, session_token)


async def proxy_audio(websocket, upstream, token, assignment_id, call_id, session_token):
    await websocket.accept()
    close_code = 1013
    try:
        async with VoiceConnection(
            f"{upstream}/iris-audio/{assignment_id}",
            additional_headers={"Authorization": f"Bearer {token}", "X-IRIS-Call-ID": call_id},
            compression=None, proxy=None, open_timeout=5, close_timeout=2,
            max_size=AUDIO_FRAME_BYTES, max_queue=8,
        ) as voice:
            tasks = [
                asyncio.create_task(relay_browser(websocket, voice)),
                asyncio.create_task(relay_voice(voice, websocket)),
                asyncio.create_task(watch_assignment(assignment_id, session_token, call_id)),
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
    except (OSError, TimeoutError, WebSocketException):
        pass
    finally:
        try:
            await websocket.close(code=close_code)
        except (OSError, RuntimeError, WebSocketDisconnect):
            # The peer can close before the two relay tasks are cancelled.
            pass
