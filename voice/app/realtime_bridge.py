import asyncio
import audioop
import base64
import json
import logging
import os
import random
import socket
import struct
import tempfile
import uuid

from urllib.parse import urlencode

from aiohttp import (
    encode_basic_auth,
    ClientError,
    ClientSession,
    ClientTimeout,
    UnixConnector,
    WSMsgType,
    web,
)

from call_context import CONSENT_QUESTION, CallContext, TOOLS
from config import settings
from db_backend import consent_words, create_backend


# Yandex Realtime
MODEL = settings.yc_model
YC_RATE = 16000

REALTIME_URL = (
    "wss://ai.api.cloud.yandex.net/v1/realtime/openai"
    f"?model=gpt://{settings.yc_folder_id}/{MODEL}"
)

# Asterisk RTP
AST_RATE = 8000
FRAME_MS = 20
FRAME_SAMPLES = AST_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES
RTP_HEADER_SIZE = 12
MAX_PLAYBACK_BYTES = AST_RATE * 30

# G.711 A-law has static RTP payload type 8
ALAW_PAYLOAD_TYPE = 8

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("iris")


def parse_rtp(packet):
    if len(packet) < RTP_HEADER_SIZE:
        return None

    if packet[0] >> 6 != 2:
        return None

    offset = 12 + (packet[0] & 0x0F) * 4

    if len(packet) < offset:
        return None

    if packet[0] & 0x10:
        if len(packet) < offset + 4:
            return None

        extension_size = struct.unpack_from(
            "!H", packet, offset + 2
        )[0]

        offset += 4 + extension_size * 4

    if offset > len(packet):
        return None

    end = len(packet)

    if packet[0] & 0x20:
        padding = packet[-1]

        if padding == 0 or padding > end - offset:
            return None

        end -= padding

    payload_type = packet[1] & 0x7F
    payload = packet[offset:end]

    return payload_type, payload


class RtpSender:

    def __init__(self):
        self.sequence = random.randint(0, 65535)
        self.timestamp = random.randint(0, 0xFFFFFFFF)
        self.ssrc = random.randint(0, 0xFFFFFFFF)
        self.first = True

    def packet(self, payload):

        second_byte = ALAW_PAYLOAD_TYPE

        if self.first:
            second_byte |= 0x80
            self.first = False

        header = struct.pack(
            "!BBHII",
            0x80,
            second_byte,
            self.sequence,
            self.timestamp,
            self.ssrc
        )

        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (
            self.timestamp + FRAME_SAMPLES
        ) & 0xFFFFFFFF

        return header + payload


class RtpProtocol(asyncio.DatagramProtocol):

    def __init__(self):
        self.queue = asyncio.Queue(maxsize=50)

    def datagram_received(self, data, addr):
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            self.queue.get_nowait()
            self.queue.put_nowait(data)


class Call:

    def __init__(self, ari, caller_id, caller_number):

        self.ari = ari
        self.caller_id = caller_id
        self.context = CallContext(ari.backend, caller_number)

        self.em_id = "em-" + uuid.uuid4().hex
        self.bridge_id = None
        self.media_attached = False

        self.transport = None
        self.proto = None
        self.dest = None

        self.ws = None
        self.tasks = []

        self.sender = RtpSender()

        self.outbuf = bytearray()

        self.up_state = None
        self.down_state = None

        self.epoch = 0
        self.current_epoch = None
        self.active_response_id = None
        self.user_item_id = None
        self.tracked_item = None
        self.audio_response_id = None
        self.audio_clipped = False
        self.played_bytes = 0
        self.pending_prompt = None
        self.summary_response = None
        self.awaiting_summary = None
        self.output_transcript = ""
        self.tool_rounds = 0
        self.pending_spoken = None
        self.transcript = None
        self.tool_tasks = set()
        self.stopping = asyncio.Event()
        self.operator_ready = asyncio.Event()
        self.operator_id = None
        self.transferred = False
        self.transfer_lock = asyncio.Lock()
        self.pin_lock = asyncio.Lock()

        self.closed = False

        self.ws_send_lock = asyncio.Lock()

        self.silence = audioop.lin2alaw(
            b"\x00" * (FRAME_SAMPLES * 2),
            2
        )

    async def send_ws(self, data):

        async with self.ws_send_lock:
            await self.ws.send_json(data)

    async def start(self):

        try:
            loop = asyncio.get_running_loop()
            caller_context = await self.context.lookup()

            # Answer the caller
            await self.ari.rest(
                "POST",
                f"/channels/{self.caller_id}/answer"
            )

            # Create local UDP socket for incoming RTP
            sock = socket.socket(
                socket.AF_INET,
                socket.SOCK_DGRAM
            )

            sock.setblocking(False)
            sock.bind(("127.0.0.1", 0))

            port = sock.getsockname()[1]

            self.transport, self.proto = (
                await loop.create_datagram_endpoint(
                    RtpProtocol,
                    sock=sock
                )
            )

            # Create mixing bridge
            bridge = await self.ari.rest(
                "POST",
                "/bridges",
                type="mixing"
            )

            self.bridge_id = bridge["id"]

            # Add caller to bridge
            await self.ari.rest(
                "POST",
                f"/bridges/{self.bridge_id}/addChannel",
                channel=self.caller_id
            )

            # Create External Media channel
            await self.ari.rest(
                "POST",
                "/channels/externalMedia",
                app=settings.ari_app,
                channelId=self.em_id,
                external_host=f"127.0.0.1:{port}",
                format="alaw",
                transport="udp",
                encapsulation="rtp",
                connection_type="client",
                direction="both"
            )

            # Read Asterisk RTP destination
            address = await self.ari.rest(
                "GET",
                f"/channels/{self.em_id}/variable",
                variable="UNICASTRTP_LOCAL_ADDRESS"
            )

            rtp_port = await self.ari.rest(
                "GET",
                f"/channels/{self.em_id}/variable",
                variable="UNICASTRTP_LOCAL_PORT"
            )

            self.dest = (
                address["value"],
                int(rtp_port["value"])
            )

            log.info(
                "RTP READY: %s:%s",
                self.dest[0],
                self.dest[1]
            )

            # Connect to Yandex Realtime
            self.ws = await self.ari.http.ws_connect(
                REALTIME_URL,
                headers={
                    "Authorization": (
                        f"Api-Key {settings.yc_api_key}"
                    )
                },
                heartbeat=20
            )

            await self.setup_session(caller_context)

            log.info(
                "IRIS AGENT READY: %s",
                settings.yc_prompt_id
            )

            # Start bidirectional audio tasks
            self.tasks = [
                asyncio.create_task(self.to_yandex()),
                asyncio.create_task(self.from_yandex()),
                asyncio.create_task(self.to_asterisk())
            ]

            log.info(
                "CALL STARTED: %s",
                self.caller_id
            )

        except Exception:
            await self.close()
            raise

    async def setup_session(self, caller_context):
        greeting_question = self.context.greeting_question(caller_context)
        session = {
            "type": "realtime",
            "prompt": {
                "id": settings.yc_prompt_id,
                "variables": {"greeting_question": greeting_question},
            },
            "tools": TOOLS,
            "output_modalities": ["audio"],
            "max_output_tokens": 500,
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": YC_RATE},
                },
                "output": {"format": {"type": "audio/pcm", "rate": YC_RATE}},
            },
        }
        await self.send_ws({"type": "session.update", "session": session})
        studio_session = await asyncio.wait_for(self.wait_for_session(), timeout=12)
        studio_instructions = (studio_session.get("instructions") or "").strip()
        call_instructions = self.context.context_message(caller_context)
        greeting_instruction = ""
        if self.context.greeting_name and caller_context == "found" and greeting_question not in studio_instructions:
            greeting_instruction = (
                "Произнеси сохранённое приветствие IRIS из системного промпта. "
                f"Замени только его последний вопрос на «{greeting_question}». Имя произнеси только один раз."
            )
        session["instructions"] = "\n\n".join(filter(None, (
            greeting_instruction, studio_instructions, call_instructions,
        )))
        await self.send_ws({"type": "session.update", "session": session})
        await asyncio.wait_for(self.wait_for_session(session["instructions"]), timeout=12)
        if greeting_instruction:
            await self.send_ws({
                "type": "conversation.item.create",
                "item": {
                    "type": "message", "role": "system",
                    "content": [{"type": "input_text", "text": greeting_instruction}],
                },
            })

    async def wait_for_session(self, instructions=None):
        async for message in self.ws:
            if message.type != WSMsgType.TEXT:
                continue
            event = json.loads(message.data)
            if event.get("type") == "error":
                code = event.get("error", {}).get("code")
                raise RuntimeError(f"Yandex session update failed: {code}")
            if event.get("type") == "session.updated":
                session = event["session"]
                if instructions is None or session.get("instructions") == instructions:
                    return session
        raise RuntimeError("Realtime WebSocket closed during setup")

    async def attach(self):
        if not self.bridge_id or self.media_attached or self.closed:
            return

        await self.ari.rest(
            "POST",
            f"/bridges/{self.bridge_id}/addChannel",
            channel=self.em_id
        )
        self.media_attached = True
        log.info("EXTERNAL MEDIA ATTACHED")

        if self.epoch == 0 and self.active_response_id is None and not self.ws.closed:
            try:
                await self.send_ws({"type": "response.create"})
            except (ConnectionError, RuntimeError):
                log.exception("IRIS GREETING REQUEST FAILED")
            else:
                log.info("IRIS GREETING REQUESTED")

    async def to_yandex(self):

        try:
            while True:

                packet = await self.proto.queue.get()

                parsed = parse_rtp(packet)

                if not parsed:
                    continue

                payload_type, payload = parsed

                if payload_type != ALAW_PAYLOAD_TYPE:
                    continue

                if not payload:
                    continue

                # A-law 8 kHz -> PCM 8 kHz
                pcm8 = audioop.alaw2lin(payload, 2)

                # PCM 8 kHz -> PCM 16 kHz
                pcm16, self.up_state = audioop.ratecv(
                    pcm8,
                    2,
                    1,
                    AST_RATE,
                    YC_RATE,
                    self.up_state
                )

                await self.send_ws({
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(
                        pcm16
                    ).decode("ascii")
                })

        except asyncio.CancelledError:
            raise

        except Exception:
            raise

    async def from_yandex(self):
        async for message in self.ws:
            if message.type != WSMsgType.TEXT:
                continue
            event = json.loads(message.data)
            kind = event.get("type")
            if kind == "input_audio_buffer.speech_started":
                await self.on_speech(event)
            elif kind == "input_audio_buffer.committed":
                self.user_item_id = event.get("item_id") or self.user_item_id
            elif kind == "response.created":
                self.active_response_id = event["response"]["id"]
                self.current_epoch = self.epoch
                self.output_transcript = ""
                if self.awaiting_summary and self.awaiting_summary[0] == self.epoch:
                    self.summary_response = (self.active_response_id, self.awaiting_summary[1])
                    self.awaiting_summary = None
            elif kind == "response.output_audio_transcript.done" and event.get("response_id") == self.active_response_id:
                self.output_transcript = event.get("transcript") or ""
            elif kind == "response.output_audio.delta":
                self.buffer_audio(event)
            elif kind == "response.done":
                self.on_response_done(event["response"])
            elif kind in ("conversation.item.input_audio_transcription.completed",
                          "conversation.item.input_audio_transcription.failed"):
                if self.transcript and not self.transcript.done() and event.get("item_id") == self.user_item_id:
                    text = event.get("transcript") or ""
                    self.transcript.set_result(text)
                    if text and not self.context.collecting_pin:
                        self.track(self.context.request("transcript", role="user", text=text))
            elif kind == "error":
                log.warning("YANDEX REALTIME ERROR: %s", event.get("error", {}).get("code"))

    async def on_speech(self, event):
        self.epoch += 1
        self.tool_rounds = 0
        self.user_item_id = event.get("item_id")
        if self.transcript and not self.transcript.done():
            self.transcript.cancel()
        self.transcript = asyncio.get_running_loop().create_future()
        response_id, self.active_response_id = self.active_response_id, None
        self.current_epoch = None
        self.outbuf.clear()
        self.pending_prompt = None
        self.pending_spoken = None
        self.awaiting_summary = None
        self.summary_response = None
        self.down_state = None
        if response_id:
            await self.send_ws({"type": "response.cancel", "response_id": response_id})
        if self.tracked_item and self.played_bytes:
            item_id, content_index = self.tracked_item
            await self.send_ws({"type": "conversation.item.truncate", "item_id": item_id,
                                "content_index": content_index, "audio_end_ms": self.played_bytes * 1000 // AST_RATE})
        self.tracked_item = None
        self.audio_response_id = None
        self.played_bytes = 0

    def buffer_audio(self, event):
        response_id = event.get("response_id")
        if response_id != self.active_response_id or self.current_epoch != self.epoch or self.transferred:
            return
        if response_id != self.audio_response_id:
            self.audio_response_id = response_id
            self.audio_clipped = False
            self.played_bytes = 0
            self.down_state = None
        if self.audio_clipped:
            return
        self.tracked_item = (event["item_id"], event.get("content_index", 0))
        pcm16 = base64.b64decode(event["delta"])
        pcm8, self.down_state = audioop.ratecv(pcm16, 2, 1, YC_RATE, AST_RATE, self.down_state)
        audio = audioop.lin2alaw(pcm8, 2)
        remaining = MAX_PLAYBACK_BYTES - len(self.outbuf)
        self.outbuf.extend(audio[:remaining])
        if len(audio) > remaining:
            self.audio_clipped = True
            log.warning("IRIS RESPONSE AUDIO CLIPPED")

    def on_response_done(self, response):
        response_id = response.get("id")
        if response_id != self.active_response_id or self.current_epoch != self.epoch:
            return
        self.active_response_id = None
        if response.get("status") != "completed":
            return
        text = self.output_transcript
        if not text:
            text = " ".join(part.get("transcript") or part.get("text") or ""
                            for item in response.get("output", []) if item.get("type") == "message"
                            for part in item.get("content", []))
        if text and response_id == self.audio_response_id and not self.audio_clipped:
            self.pending_spoken = (self.epoch, text)
            if self.summary_response == (response_id, self.context.version):
                asked = bool(CONSENT_QUESTION.search(text))
                matched = self.context.summary in consent_words(text)
                log.info("IRIS CONSENT AUDIO: question=%s summary=%s", asked, matched)
                if asked and matched:
                    self.pending_prompt = (self.epoch, self.context.version)
        items = [item for item in response.get("output", []) if item.get("type") == "function_call" and item.get("call_id")]
        if items:
            self.tool_rounds += 1
            self.track(self.finish_tools(items, self.epoch, self.user_item_id, self.transcript))

    def track(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tool_tasks.add(task)
        task.add_done_callback(self.tool_done)
        return task

    def tool_done(self, task):
        self.tool_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("IRIS function handling failed", exc_info=task.exception())
            self.stopping.set()

    async def finish_tools(self, items, epoch, user_item_id, transcription):
        summary = False
        for item in items:
            transcript = ""
            if item.get("name") == "confirm_ticket" and transcription is not None:
                try:
                    transcript = await asyncio.wait_for(asyncio.shield(transcription), timeout=3)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    if transcription.cancelled():
                        return
                    raise
            if epoch != self.epoch or self.closed:
                return
            result = await self.context.run_tool(item, epoch, user_item_id, transcript, self.transfer)
            log.info("IRIS TOOL %s: %s", item.get("name"), result["status"])
            if result["status"] == "draft":
                log.info("IRIS DRAFT DEPARTMENT: %s", result["department"])
            if result["status"] == "draft" or (result["status"] == "confirmation_required" and
                                                   item.get("name") == "confirm_ticket" and self.context.version):
                summary = True
            if self.transferred:
                return
            await self.send_ws({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": item["call_id"],
                "output": json.dumps(result, ensure_ascii=False),
            }})
        if epoch == self.epoch:
            if self.tool_rounds >= 8:
                log.warning("IRIS WAITING FOR NEW INPUT AFTER TOOL LIMIT")
                return
            if summary:
                await self.send_ws({"type": "conversation.item.create", "item": {
                    "type": "message", "role": "system", "content": [{"type": "input_text", "text":
                        f"В следующем ответе произнеси только следующий текст дословно. Дождись отдельной реплики клиента. «{self.context.summary_text} Передать обращение специалисту?»"}],
                }})
                self.awaiting_summary = (epoch, self.context.version)
            await self.send_ws({"type": "response.create"})

    async def on_digit(self, digit):
        async with self.pin_lock:
            result = await self.context.enter_digit(digit)
        if result is None or self.closed or not self.ws or self.ws.closed:
            return
        message = {"verified": "Проверка пройдена. Продолжи запрос клиента.",
                   "incorrect_pin": "Введён неверный PIN. Предложи повторить попытку.",
                   "verification_locked": "Проверка временно заблокирована. Предложи помощь специалиста."}.get(
            result, "Сейчас проверка доступа недоступна. Предложи помощь специалиста.")
        if self.active_response_id is not None:
            await self.send_ws({"type": "response.cancel", "response_id": self.active_response_id})
            self.active_response_id = None
            self.outbuf.clear()
        await self.send_ws({"type": "conversation.item.create", "item": {
            "type": "message", "role": "system", "content": [{"type": "input_text", "text": message}],
        }})
        await self.send_ws({"type": "response.create"})

    async def transfer(self, saved):
        endpoint = settings.department_endpoints.get(saved["department"])
        if not endpoint:
            return {"status": "transfer_unavailable", "ticket_id": saved["ticket_id"]}
        async with self.transfer_lock:
            if self.transferred:
                return {"status": "in_progress", "ticket_id": saved["ticket_id"]}
            ticket_id = saved["ticket_id"]
            status = await self.context.request("transfer_state", ticket_id=ticket_id, old="queued", new="routing")
            if status["status"] != "routing":
                return status
            operator_id = "op-" + uuid.uuid4().hex
            self.operator_id = operator_id
            self.operator_ready.clear()
            self.ari.operators[operator_id] = self
            media_detached = False
            try:
                await self.ari.rest("POST", "/channels", endpoint=endpoint, app=settings.ari_app,
                                    appArgs=ticket_id, channelId=operator_id, timeout=18)
                status = await self.context.request("transfer_state", ticket_id=ticket_id, old="routing",
                                                    new="waiting_for_operator")
                if status["status"] != "waiting_for_operator":
                    raise RuntimeError("Backend did not confirm the waiting state")
                await asyncio.wait_for(self.operator_ready.wait(), timeout=20)
                if self.closed or self.operator_id != operator_id:
                    raise RuntimeError("Call ended before operator joined")
                await self.ari.rest("POST", f"/bridges/{self.bridge_id}/addChannel", channel=operator_id)
                await self.ari.rest("POST", f"/bridges/{self.bridge_id}/removeChannel", channel=self.em_id)
                media_detached = True
                status = await self.context.request("transfer_state", ticket_id=ticket_id,
                                                    old="waiting_for_operator", new="in_progress")
                if status["status"] != "in_progress":
                    raise RuntimeError("Backend did not confirm operator connection")
                self.transferred = True
                self.outbuf.clear()
                await self.ws.close()
                return {"status": "in_progress", "ticket_id": ticket_id}
            except (asyncio.TimeoutError, ClientError, RuntimeError, OSError):
                return {"status": "transfer_unavailable", "ticket_id": ticket_id}
            finally:
                if not self.transferred:
                    self.ari.operators.pop(operator_id, None)
                    self.operator_id = None
                    await self.ari.safe_delete(f"/channels/{operator_id}")
                    for old in ("waiting_for_operator", "routing", "in_progress"):
                        result = await self.context.request("transfer_state", ticket_id=ticket_id, old=old, new="queued")
                        if result["status"] == "queued":
                            break
                    if media_detached and not self.closed:
                        await self.ari.rest("POST", f"/bridges/{self.bridge_id}/addChannel", channel=self.em_id)

    async def to_asterisk(self):

        loop = asyncio.get_running_loop()
        next_time = loop.time()

        try:
            while True:

                if self.dest and self.transport:

                    if self.transferred:
                        return
                    if self.outbuf:

                        frame = bytes(
                            self.outbuf[:FRAME_BYTES]
                        )

                        del self.outbuf[:FRAME_BYTES]
                        self.played_bytes += len(frame)
                        frame += self.silence[len(frame):]

                    else:
                        frame = self.silence

                    packet = self.sender.packet(frame)

                    self.transport.sendto(
                        packet,
                        self.dest
                    )

                if self.dest and self.transport and not self.outbuf and self.pending_spoken:
                    epoch, text = self.pending_spoken
                    self.pending_spoken = None
                    if epoch == self.epoch:
                        self.track(self.context.request("transcript", role="assistant", text=text))
                if self.dest and self.transport and not self.outbuf and self.pending_prompt:
                    epoch, version = self.pending_prompt
                    self.pending_prompt = None
                    if epoch == self.epoch and version == self.context.version and self.played_bytes:
                        self.track(self.mark_summary_spoken(epoch, version))
                if not self.outbuf and self.active_response_id is None:
                    self.tracked_item = None
                next_time = max(next_time + FRAME_MS / 1000, loop.time())

                await asyncio.sleep(
                    max(0, next_time - loop.time())
                )

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception("TO ASTERISK FAILED")

    async def mark_summary_spoken(self, epoch, version):
        await asyncio.sleep(FRAME_MS / 1000)
        if epoch != self.epoch or version != self.context.version:
            return
        result = await self.context.request("mark_spoken", version=version)
        if result["status"] == "spoken" and epoch == self.epoch and version == self.context.version:
            self.context.prompt_epoch = epoch
            log.info("IRIS CONSENT PROMPT PLAYED")

    async def close(self):

        if self.closed:
            return

        self.closed = True

        for task in [*self.tasks, *self.tool_tasks]:
            task.cancel()

        if self.tasks or self.tool_tasks:
            await asyncio.gather(
                *self.tasks, *self.tool_tasks,
                return_exceptions=True
            )

        if self.ws and not self.ws.closed:
            await self.ws.close()

        if self.transport:
            self.transport.close()

        await self.ari.safe_delete(
            f"/channels/{self.em_id}"
        )

        if self.operator_id:
            self.ari.operators.pop(self.operator_id, None)
            await self.ari.safe_delete(f"/channels/{self.operator_id}")
        if self.transferred and self.context.saved:
            await self.context.request("transfer_state", ticket_id=self.context.saved["ticket_id"],
                                       old="in_progress", new="closed")
        await self.context.request("end")

        if self.bridge_id:
            await self.ari.safe_delete(
                f"/bridges/{self.bridge_id}"
            )

        log.info(
            "CALL CLOSED: %s",
            self.caller_id
        )


class Ari:

    def __init__(self, http, backend):

        self.http = http
        self.backend = backend

        self.headers = {"Authorization": encode_basic_auth(settings.ari_username, settings.ari_password)}

        self.calls = {}
        self.media = {}
        self.operators = {}
        self.jobs = {}

    async def rest(self, method, path, **params):

        url = settings.ari_url.rstrip("/") + path

        async with self.http.request(
            method,
            url,
            params=params,
            headers=self.headers
        ) as response:

            body = await response.text()

            if response.status >= 400:
                raise RuntimeError(
                    f"ARI {method} {path}: "
                    f"{response.status} {body}"
                )

            if not body:
                return None

            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return body

    async def safe_delete(self, path):

        try:
            await self.rest("DELETE", path)

        except Exception as error:
            log.warning(
                "CLEANUP %s: %s",
                path,
                error
            )

    async def supervise(self, call):
        channel_id = call.caller_id
        try:
            if call.stopping.is_set():
                return
            await call.start()
            if call.stopping.is_set():
                return
            await call.attach()
            stop = asyncio.create_task(call.stopping.wait())
            try:
                while not call.stopping.is_set():
                    done, _ = await asyncio.wait([stop, *call.tasks], return_when=asyncio.FIRST_COMPLETED)
                    if stop in done:
                        break
                    if call.transferred:
                        await stop
                        break
                    for task in done:
                        task.result()
                    raise RuntimeError("Audio path stopped")
            finally:
                stop.cancel()
                await asyncio.gather(stop, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("IRIS CALL FAILED: %s", channel_id)
        finally:
            try:
                await call.close()
                await self.safe_delete(f"/channels/{channel_id}")
            finally:
                self.calls.pop(channel_id, None)
                self.media.pop(call.em_id, None)
                self.jobs.pop(channel_id, None)

    async def on_event(self, event):
        kind = event.get("type")
        channel = event.get("channel", {})
        channel_id = channel.get("id")
        if not channel_id:
            return
        if kind == "StasisStart":
            if channel_id in self.operators:
                self.operators[channel_id].operator_ready.set()
            elif channel_id not in self.media and channel_id not in self.calls and not channel_id.startswith(("em-", "op-")):
                call = Call(self, channel_id, (channel.get("caller") or {}).get("number"))
                self.calls[channel_id] = call
                self.media[call.em_id] = call
                self.jobs[channel_id] = asyncio.create_task(self.supervise(call))
        elif kind == "ChannelDtmfReceived" and channel_id in self.calls:
            call = self.calls[channel_id]
            call.track(call.on_digit(event.get("digit") or ""))
        elif kind in ("StasisEnd", "ChannelDestroyed"):
            if channel_id in self.operators:
                call = self.operators[channel_id]
                if call.transferred:
                    call.stopping.set()
                else:
                    call.operator_id = None
                    call.operator_ready.set()
            elif channel_id in self.calls:
                call = self.calls[channel_id]
                call.stopping.set()
            elif channel_id in self.media and not self.media[channel_id].transferred:
                self.media[channel_id].stopping.set()

    async def disconnect(self):
        tasks = list(self.jobs.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self):

        ws_base = (
            settings.ari_url
            .replace("https://", "wss://", 1)
            .replace("http://", "ws://", 1)
            .rstrip("/")
            + "/events"
        )

        query = urlencode({
            "app": settings.ari_app,
            "subscribeAll": "false",
        })

        ws_url = f"{ws_base}?{query}"

        async with self.http.ws_connect(
            ws_url,
            headers=self.headers,
            heartbeat=30
        ) as websocket:

            log.info(
                "ARI CONNECTED: app=%s",
                settings.ari_app
            )

            async for message in websocket:

                if message.type == WSMsgType.TEXT:

                    event = json.loads(message.data)

                    await self.on_event(event)

                elif message.type == WSMsgType.ERROR:

                    raise RuntimeError(
                        "ARI WebSocket error"
                    )


async def main():

    if not settings.ari_username or not settings.ari_password:
        raise RuntimeError("ARI credentials are missing")
    if not settings.yc_api_key:
        raise RuntimeError("YC_API_KEY missing")

    if not settings.yc_folder_id:
        raise RuntimeError("YC_FOLDER_ID missing")

    if not settings.yc_prompt_id:
        raise RuntimeError("YC_PROMPT_ID missing")

    database_path = os.getenv("IRIS_DB_PATH", "/var/lib/iris/iris_demo.db")
    runner = web.AppRunner(create_backend(database_path, os.getenv("IRIS_CATALOG_PATH"),
                                          os.getenv("IRIS_COVERAGE_PATH")), access_log=None)
    with tempfile.TemporaryDirectory(prefix="iris-backend-") as directory:
        await runner.setup()
        try:
            socket_path = os.path.join(directory, "api.sock")
            await web.UnixSite(runner, socket_path).start()
            await run_bridge(socket_path)
        finally:
            await runner.cleanup()


async def run_bridge(socket_path):
    async with (
        ClientSession(timeout=ClientTimeout(total=60)) as http,
        ClientSession(connector=UnixConnector(path=socket_path), timeout=ClientTimeout(total=2)) as backend,
    ):
        ari = Ari(http, backend)

        log.info("IRIS REALTIME BRIDGE STARTING")
        log.info("MODEL: %s", MODEL)
        log.info("ARI APP: %s", settings.ari_app)

        while True:

            try:
                await ari.run()

            except asyncio.CancelledError:
                raise

            except Exception:
                log.exception("ARI CONNECTION LOST")

            finally:
                await ari.disconnect()

            log.info("RECONNECTING TO ARI IN 3 SECONDS")

            await asyncio.sleep(3)


if __name__ == "__main__":

    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        log.info("IRIS BRIDGE STOPPED")
