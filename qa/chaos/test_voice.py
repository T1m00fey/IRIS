"""Run the Voice CoreClient through a local proxy against a disposable Core."""

import asyncio
import sys
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, web

from stand import API, ROOT, TOKEN, local_core, reserve_port

sys.path.insert(0, str(ROOT / "voice" / "app"))
from core_client import CoreClient
from call_outbox import CallOutbox

# Avoid loading the worktree's optional .env when importing the Voice worker.
with patch.dict(sys.modules, {"config": SimpleNamespace(settings=SimpleNamespace(yc_model="qa", yc_folder_id="qa"))}):
    from realtime_bridge import Call


@asynccontextmanager
async def fault_proxy(core, session, handler):
    async def dispatch(request):
        async def forward():
            async with session.request(
                request.method, core.url + request.path_qs,
                headers={"Authorization": request.headers["Authorization"], "Content-Type": "application/json"},
                data=await request.read(),
            ) as reply:
                return web.Response(status=reply.status, body=await reply.read(), content_type=reply.content_type)
        return await handler(request, forward)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", dispatch)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        with reserve_port() as listener:
            listener.listen()
            port = listener.getsockname()[1]
            await web.SockSite(runner, listener).start()
            yield CoreClient(session, f"http://127.0.0.1:{port}", TOKEN)
    finally:
        await runner.cleanup()


class VoiceFaults(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.core = self.enterContext(local_core())
        self.manager = self.core.login("manager")

    async def test_voice_recovers_from_503_and_lost_commit_response(self):
        attempts = []

        async def inject(request, forward):
            if not request.path.endswith("/messages"):
                return await forward()
            attempts.append(await request.json())
            if len(attempts) == 1:
                return web.Response(status=503)
            reply = await forward()
            if len(attempts) == 2:
                self.assertEqual(reply.status, 200)
                request.transport.abort()
            return reply

        async with ClientSession() as session, fault_proxy(self.core, session, inject) as client:
            call = await client.post("register", client.calls_url, {"provider_call_id": "asterisk:qa-voice-retry"})
            path = client.call_url(call["id"])
            self.assertEqual((await client.post("connect", path + "/connected"))["status"], "active")
            saved = await client.append_message(call["id"], "qa-retry", "customer", "Synthetic text")
            self.assertIsNotNone(saved)
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(payload == attempts[0] for payload in attempts))
        status, messages, _ = self.core.request("GET", API + f"/calls/{call['id']}/messages", headers=self.manager)
        self.assertEqual((status, [row["id"] for row in messages]), (200, [saved["id"]]))

    async def test_voice_transcript_recovers_after_retry_window(self):
        attempts = 0
        online = False

        async def inject(request, forward):
            nonlocal attempts
            if request.path.endswith("/messages") and not online:
                attempts += 1
                return web.Response(status=503)
            return await forward()

        async with ClientSession() as session, fault_proxy(self.core, session, inject) as client:
            provider_id = "asterisk:qa-transcript-gap"
            outbox_path = self.core.directory / "voice-outbox"
            outbox = CallOutbox(outbox_path, client)
            journal = outbox.begin(provider_id, None)
            call = await client.post("start", client.calls_url, {"provider_call_id": provider_id})
            call_id = call["id"]
            await client.post("connect", client.call_url(call_id) + "/connected")
            journal.write("1-connected", None)
            worker = Call(SimpleNamespace(backend=None, core=client), "qa-transcript-gap", None)
            worker.core_active = asyncio.get_running_loop().create_future()
            worker.core_active.set_result(call_id)
            for event_id, message in (("before", "Synthetic first message"), ("after", "Synthetic second message")):
                spoken_at = datetime.now(UTC).isoformat()
                entry = journal.message({
                    "event_id": event_id, "speaker": "customer", "text": message, "created_at": spoken_at,
                })
                worker.transcript_queue.put_nowait((entry, event_id, "customer", message, spoken_at))
            worker.transcript_queue.put_nowait(None)
            await asyncio.wait_for(worker.persist_transcript(), 10)
            self.assertEqual(attempts, 6)
            self.assertEqual(len(list(journal.directory.glob("*-message.json"))), 2)
            online = True
            restarted = CallOutbox(outbox_path, client)
            self.assertIn(call_id, restarted.pending)
            await asyncio.wait_for(restarted.replay(call_id), 10)
            self.assertFalse(restarted.pending)
        status, messages, _ = self.core.request("GET", API + f"/calls/{call_id}/messages", headers=self.manager)
        self.assertEqual(status, 200)
        self.assertEqual([row["text"] for row in messages], ["Synthetic first message", "Synthetic second message"],
                         "Voice lost a queued transcript event after three 503 responses")
