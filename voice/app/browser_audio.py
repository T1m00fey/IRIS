import asyncio
import audioop
import hmac
import sys
import uuid

from aiohttp import ClientError, WSMsgType, web

from rtp import ALAW_PAYLOAD_TYPE, FRAME_BYTES, FRAME_MS, RtpProtocol, RtpSender, parse_rtp


PCM_FRAME_BYTES = FRAME_BYTES * 2


class BrowserMedia:
    def __init__(self, ari, ws):
        self.ari = ari
        self.ws = ws
        self.channel_id = "em-browser-" + uuid.uuid4().hex
        self.ready = asyncio.Event()
        self.ended = asyncio.Event()
        self.transport = None
        self.protocol = None
        self.destination = None
        self.connected = False
        self.close_code = 1000

    async def open_rtp(self, application):
        self.transport, self.protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            RtpProtocol, local_addr=("127.0.0.1", 0),
        )
        self.ari.browser_media[self.channel_id] = self
        port = self.transport.get_extra_info("sockname")[1]
        path = f"/channels/{self.channel_id}"
        await self.ari.rest("POST", "/channels/externalMedia", app=application,
                            channelId=self.channel_id, external_host=f"127.0.0.1:{port}",
                            format="alaw", transport="udp", encapsulation="rtp",
                            connection_type="client", direction="both")
        await asyncio.wait_for(self.ready.wait(), timeout=3)
        address = await self.ari.rest("GET", f"{path}/variable", variable="UNICASTRTP_LOCAL_ADDRESS")
        port = await self.ari.rest("GET", f"{path}/variable", variable="UNICASTRTP_LOCAL_PORT")
        self.destination = (address["value"], int(port["value"]))

    async def from_browser(self):
        sender = RtpSender()
        try:
            async for msg in self.ws:
                if msg.type != WSMsgType.BINARY or len(msg.data) != PCM_FRAME_BYTES:
                    self.close_code = 1003
                    return
                if self.connected:
                    pcm = msg.data if sys.byteorder == "little" else audioop.byteswap(msg.data, 2)
                    self.transport.sendto(sender.packet(audioop.lin2alaw(pcm, 2)), self.destination)
        finally:
            self.ended.set()

    async def to_browser(self):
        pcm_buffer = bytearray()
        while True:
            packet = await self.protocol.queue.get()
            parsed = parse_rtp(packet)
            if parsed is None or parsed[0] != ALAW_PAYLOAD_TYPE:
                continue
            pcm = audioop.alaw2lin(parsed[1], 2)
            if sys.byteorder != "little":
                pcm = audioop.byteswap(pcm, 2)
            pcm_buffer.extend(pcm)
            while len(pcm_buffer) >= PCM_FRAME_BYTES:
                await self.ws.send_bytes(bytes(pcm_buffer[:PCM_FRAME_BYTES]))
                del pcm_buffer[:PCM_FRAME_BYTES]

    async def close(self):
        self.ari.browser_media.pop(self.channel_id, None)
        if self.transport is not None:
            self.transport.close()
            await self.ari.safe_delete(f"/channels/{self.channel_id}")


def create_browser_audio_app(ari, voice_token):
    app = web.Application()

    async def browser_audio(request):
        received = request.headers.get("Authorization", "").encode()
        expected = f"Bearer {voice_token}".encode()
        if not voice_token or not hmac.compare_digest(received, expected):
            raise web.HTTPUnauthorized()
        call_id = request.headers.get("X-IRIS-Call-ID")
        assignment_id = request.match_info["assignment_id"]
        call = ari.browser_calls.get(call_id)
        if call is None:
            raise web.HTTPNotFound()
        commands = await ari.core.commands(call_id)
        if not any(command.get("kind") == "connect" and command.get("assignment_id") == assignment_id
                   for command in commands or []):
            raise web.HTTPNotFound()
        if call.stopping.is_set() or call.closed or call.transferred or call.browser_task is not None:
            raise web.HTTPConflict()
        ws = web.WebSocketResponse(heartbeat=15, timeout=1, max_msg_size=PCM_FRAME_BYTES + 1,
                                   compress=False, writer_limit=PCM_FRAME_BYTES * 8)
        call.browser_task = asyncio.current_task()
        media = BrowserMedia(ari, ws)
        try:
            await ws.prepare(request)
            call.browser_operator = (assignment_id, media)
            await call.accept_browser_operator(call_id, assignment_id, media)
        finally:
            call.browser_operator = None
            call.browser_task = None
            if ws.prepared:
                await ws.close(code=media.close_code)
        return ws

    app.router.add_get("/iris-audio/{assignment_id}", browser_audio)
    return app
