import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, ClientTimeout, web
from aiohttp.test_utils import TestClient, TestServer

from browser_audio import create_browser_audio_app
from call_context import CallContext
from call_outbox import CallOutbox
from core_client import CoreClient, DeliveryError
from realtime_bridge import Ari, Call


class ReliabilityTests(IsolatedAsyncioTestCase):
    async def test_crm_and_voice_backend_fail_independently_and_recover(self):
        crm_up = False
        backend_up = False

        async def lookup(request):
            if not crm_up:
                raise web.HTTPServiceUnavailable()
            return web.json_response({"status": "found", "can_verify": False, "first_name": "Анна"})

        async def backend(request):
            if not backend_up:
                raise web.HTTPServiceUnavailable()
            return web.json_response({"status": "unknown"})

        app = web.Application()
        app.router.add_post("/api/v1/voice/caller-lookup", lookup)
        app.router.add_post("/internal/voice/{action}", backend)
        async with TestServer(app) as server, ClientSession() as http:
            core = CoreClient(http, str(server.make_url("/")), "fixture")
            context = CallContext(http, "+70000000042", core)
            with patch("call_context.BACKEND_URL", str(server.make_url("/internal/voice"))):
                self.assertEqual(await context.lookup(), "unavailable")
                self.assertEqual(await context.request("start"), {"status": "backend_unavailable"})
                crm_up = True
                self.assertEqual(await context.lookup(), "found")
                backend_up = True
                self.assertEqual(await context.request("start"), {"status": "unknown"})

    async def test_outbox_replays_after_restart_and_lost_ticket_receipt(self):
        available = False
        lost_receipt = True
        requests = []
        messages = {}
        tickets = {}

        async def core(request):
            nonlocal lost_receipt
            action = request.path.rsplit("/", 1)[-1]
            requests.append(action)
            if not available:
                raise web.HTTPServiceUnavailable()
            if action == "calls":
                return web.json_response({"id": call_id})
            if action == "messages":
                body = await request.json()
                receipt = messages.setdefault(body["event_id"], {
                    "id": len(messages) + 1, "created_at": "2026-12-01T00:00:00Z",
                })
                return web.json_response(receipt)
            if action == "ticket":
                body = await request.json()
                tickets.setdefault(body["handoff"]["ticket_id"], body)
                if lost_receipt:
                    lost_receipt = False
                    request.transport.abort()
            return web.json_response({})

        app = web.Application()
        app.router.add_post("/{path:.*}", core)
        with TemporaryDirectory() as directory:
            async with TestServer(app) as server, ClientSession() as http:
                client = CoreClient(http, str(server.make_url("/")), "fixture")
                outbox = CallOutbox(directory, client)
                journal = outbox.begin("asterisk:qa", None)
                call_id = journal.directory.name
                journal.write("1-connected", None)
                journal.message({"event_id": "customer:consent", "speaker": "customer", "text": "Да"})
                journal.ticket({"ticket_id": "qa-ticket", "department": "sales", "confirmation": {
                    "item_id": "consent", "text": "Да",
                }, "draft": {"description": "Запрос", "spoken_description": "Запрос"}})
                with self.assertRaises(DeliveryError):
                    await outbox.replay(call_id)
                available = True
                restarted = CallOutbox(directory, client)
                await restarted.replay(call_id)
                self.assertEqual(requests[-1], "finish")
                self.assertEqual(requests.count("ticket"), 2)
                self.assertEqual(len(messages), 1)
                self.assertEqual(len(tickets), 1)
                self.assertFalse(CallOutbox(directory, client).pending)

    async def test_unsafe_post_is_not_retried_after_timeout(self):
        requests = []

        async def stall(request):
            requests.append(request.path)
            await asyncio.sleep(0.3)
            return web.json_response({})

        app = web.Application()
        app.router.add_post("/{path:.*}", stall)
        async with TestServer(app) as server, ClientSession() as http:
            client = CoreClient(http, str(server.make_url("/")), "fixture")
            with patch("core_client.REQUEST_TIMEOUT", ClientTimeout(total=0.06)):
                self.assertIsNone(await client.post("unclassified write", client.calls_url))
                self.assertIsNone(await client.append_message("qa", "one", "customer", "Да"))
        self.assertEqual(requests.count("/api/v1/voice/calls"), 1)
        self.assertEqual(requests.count("/api/v1/voice/calls/qa/messages"), 3)

    async def test_ari_cleanup_survives_restart_and_readiness_reports_backlog(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            ari = Ari(None, None)
            ari.configure_cleanup(path)
            resource = "/bridges/iris-fixture"
            ari.remember_resource(resource)
            ari.rest = AsyncMock(side_effect=TimeoutError)
            await ari.safe_delete(resource)
            restarted = Ari(None, None)
            restarted.configure_cleanup(path)
            async with TestClient(TestServer(create_browser_audio_app(restarted, None))) as client:
                self.assertEqual((await client.get("/health/live")).status, 200)
                response = await client.get("/health/ready")
                self.assertEqual(response.status, 503)
                self.assertEqual((await response.json())["checks"]["telephony_cleanup_pending"], 1)
                restarted.connected = True
                restarted.rest = AsyncMock()
                await restarted.safe_delete(resource)
                restarted.rest.assert_awaited_once_with("DELETE", resource)
                self.assertEqual((await client.get("/health/ready")).status, 200)
            self.assertFalse(list(path.iterdir()))

    async def test_ambiguous_assignment_failure_stops_call_for_atomic_release(self):
        ari = Ari(None, None)
        ari.core = AsyncMock()
        ari.core.assignment_result.return_value = None
        call = Call(ari, "fixture", None)
        await call.resolve_connection_failure("call", "assignment")
        self.assertTrue(call.media_failed)
        self.assertTrue(call.stopping.is_set())
