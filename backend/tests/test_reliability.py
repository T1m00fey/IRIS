import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from sqlalchemy.exc import OperationalError

from app import main
from app.api import operations, operator_audio


def storage_failure():
    return OperationalError(None, None, OSError("injected storage outage"))


class ReliabilityTests(IsolatedAsyncioTestCase):
    async def test_dispatcher_resumes_after_failure_and_readiness_recovers(self):
        app = SimpleNamespace(state=SimpleNamespace(dispatch_ok=float("-inf")))
        request = SimpleNamespace(app=app)
        recovered = asyncio.Event()

        with (patch.object(main, "SessionLocal"), patch.object(main.service, "enabled", return_value=True),
              patch.object(main, "dispatch_pending_calls", side_effect=[storage_failure(), None]) as job):
            self.assertEqual(main.health(request).status_code, 503)

            async def tick(delay):
                if job.call_count == 2:
                    recovered.set()
                    await asyncio.Future()

            with patch.object(main.asyncio, "sleep", tick):
                worker = asyncio.create_task(main.run_dispatcher(app))
                try:
                    await asyncio.wait_for(recovered.wait(), 2)
                    self.assertEqual(main.health(request).status_code, 200)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

    async def test_sse_storage_failure_closes_stream_and_retry_replays_cursor(self):
        request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False), query_params={"cursor": "6"})
        with patch.object(operations, "latest_event_id", return_value=8):
            def outage(cursor):
                raise storage_failure()

            response = await operations.stream_events(request, "6", outage)
            await anext(response.body_iterator)
            with self.assertRaises(StopAsyncIteration):
                await anext(response.body_iterator)

            response = await operations.stream_events(request, None, lambda cursor: [(cursor + 1, "{}")])
            await anext(response.body_iterator)
            self.assertEqual(await anext(response.body_iterator), "id: 7\nevent: change\ndata: {}\n\n")
            await response.body_iterator.aclose()

    async def test_operator_audio_relay_reports_voice_handshake_failure(self):
        socket = AsyncMock()
        socket.cookies = {}

        class UnavailableVoice:
            async def __aenter__(self):
                raise TimeoutError()

            async def __aexit__(self, *args):
                return False

        with (patch.dict(operator_audio.os.environ, {"IRIS_VOICE_TOKEN": "fixture"}),
              patch.object(operator_audio, "audio_upstream", return_value="ws://127.0.0.1:1"),
              patch.object(operator_audio.service, "enabled", return_value=True),
              patch.object(operator_audio, "same_origin", return_value=True),
              patch.object(operator_audio, "authorized_call_id", return_value="qa-call"),
              patch.object(operator_audio, "VoiceConnection", return_value=UnavailableVoice())):
            await operator_audio.operator_audio(socket, "a" * 32)
        socket.accept.assert_awaited_once()
        socket.close.assert_awaited_once_with(code=1013)
