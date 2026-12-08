import asyncio
import logging
from urllib.parse import quote

from aiohttp import ClientError, ClientTimeout


log = logging.getLogger("iris")
REQUEST_TIMEOUT = ClientTimeout(total=2)
RETRYABLE_POSTS = {"caller lookup", "transcript", "start", "connected", "finish", "ticket", "handoff",
                   "failed", "ack", "reconcile calls", "revoke identification"}
CORE_DEPARTMENTS = {
    "sales": "connection",
    "technical_support": "technical_support",
    "critical_issues": "critical_issues",
}
CORE_SPECIALIZATIONS = {"sales": "SALES", "technical_support": "L1", "critical_issues": "L2"}


class DeliveryError(Exception):
    def __init__(self, reason, retryable):
        super().__init__(reason)
        self.retryable = retryable


class CoreClient:
    def __init__(self, http, base_url, token):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.voice_url = f"{self.base_url}/api/v1/voice"
        self.calls_url = f"{self.voice_url}/calls"
        self.headers = {"Authorization": f"Bearer {token}"}

    def call_url(self, call_id):
        return f"{self.calls_url}/{quote(call_id, safe='')}"

    async def request(self, method, action, url, payload=None, response_type=dict, *, durable=False):
        send = self.http.post if method == "POST" else self.http.get
        attempts = 3 if method == "GET" or action in RETRYABLE_POSTS or durable else 1
        for attempt in range(attempts):
            try:
                async with send(url, headers=self.headers, json=payload,
                                timeout=REQUEST_TIMEOUT, allow_redirects=False) as response:
                    if 200 <= response.status < 300:
                        body = await response.json()
                        if isinstance(body, response_type):
                            return body
                        error = "invalid response"
                    else:
                        error = f"HTTP {response.status}"
                        if response.status not in (408, 425, 429) and response.status < 500:
                            if durable:
                                raise DeliveryError(error, retryable=response.status not in (400, 409, 422))
                            log.warning("IRIS CORE %s: HTTP %s", action, response.status)
                            return None
            except (ClientError, TimeoutError, ValueError) as exc:
                error = type(exc).__name__
            if attempt + 1 < attempts:
                await asyncio.sleep(0.2 * (attempt + 1))
        if durable:
            raise DeliveryError(error, retryable=True)
        log.warning("IRIS CORE %s: %s", action, error)
        return None

    async def post(self, action, url, payload=None, *, durable=False):
        return await self.request("POST", action, url, payload, durable=durable)

    async def ready(self):
        try:
            async with self.http.get(f"{self.base_url}/health/ready", timeout=REQUEST_TIMEOUT,
                                     allow_redirects=False) as response:
                return response.status == 200
        except (ClientError, TimeoutError):
            return False

    async def lookup_caller(self, phone):
        if not phone or len(phone) > 64:
            return {"status": "unknown", "can_verify": False}
        return await self.post("caller lookup", f"{self.voice_url}/caller-lookup", {"caller_phone": phone})

    async def list_live_asterisk_calls(self):
        return await self.request("GET", "list live Asterisk calls", f"{self.voice_url}/live-asterisk-calls")

    async def reconcile_calls(self, call_ids):
        return await self.post("reconcile calls", f"{self.voice_url}/reconcile-calls", {"call_ids": call_ids})

    async def revoke_identification(self, call_id):
        return await self.post("revoke identification", f"{self.call_url(call_id)}/revoke-identification")

    async def get_account(self, call_id):
        return await self.request("GET", "account", f"{self.call_url(call_id)}/account")

    async def append_message(self, call_id, event_id, speaker, text, created_at=None):
        return await self.post("transcript", f"{self.call_url(call_id)}/messages", {
            "event_id": event_id, "speaker": speaker, "text": text, "created_at": created_at,
        })

    @staticmethod
    def registration(provider_call_id, caller_phone):
        registration = {"provider_call_id": provider_call_id}
        if isinstance(caller_phone, str) and 0 < len(caller_phone) <= 64:
            registration["caller_phone"] = caller_phone
        return registration

    async def report_call(self, provider_call_id, caller_phone, connected, finished, *, active=None, ticket_task=None,
                          deferred_finish=False):
        def set_active(call_id):
            if active is not None and not active.done():
                active.set_result(call_id)

        registration = self.registration(provider_call_id, caller_phone)
        try:
            record = await self.post("start", self.calls_url, registration)
            if record is None:
                return
            call_id = record.get("id")
            if not isinstance(call_id, str) or not call_id:
                log.warning("IRIS CORE start: response has no call ID")
                return

            call_url = self.call_url(call_id)
            was_connected = await connected
            connection_record = None
            if was_connected:
                connection_record = await self.post("connected", f"{call_url}/connected")
            core_active = connection_record is not None and connection_record.get("status") == "active"
            set_active(call_id if core_active else None)

            if deferred_finish:
                return
            status = await finished
            if was_connected and connection_record is None:
                await self.post("connected", f"{call_url}/connected")
            pending_ticket = ticket_task() if ticket_task is not None else None
            if pending_ticket is not None:
                try:
                    await pending_ticket
                except Exception as error:
                    log.warning("IRIS CORE ticket sync: %s", type(error).__name__)
            await self.post("finish", f"{call_url}/finish", {"status": status, "outcome": "unknown"})
        finally:
            set_active(None)

    async def save_ticket(self, call_id, saved, draft, confirmation_id, confirmation_text, *, durable=False):
        department = CORE_DEPARTMENTS.get(saved["department"])
        if department is None:
            if durable:
                raise DeliveryError("unknown department", retryable=False)
            log.warning("IRIS CORE ticket: no department mapping")
            return None
        call_url = self.call_url(call_id)
        if durable:
            message = await self.post("transcript", f"{call_url}/messages", {
                "event_id": "customer:" + confirmation_id, "speaker": "customer", "text": confirmation_text,
            }, durable=True)
        else:
            message = await self.append_message(call_id, "customer:" + confirmation_id, "customer", confirmation_text)
        if message is None:
            return None
        message_id = message.get("id")
        confirmed_at = message.get("created_at")
        if type(message_id) is not int or message_id <= 0 or not isinstance(confirmed_at, str):
            if durable:
                raise DeliveryError("invalid consent receipt", retryable=True)
            log.warning("IRIS CORE consent: invalid message ID or timestamp")
            return None

        description = draft["description"]
        address = draft.get("address")
        if isinstance(address, str) and address.strip() and address.casefold() not in description.casefold():
            description += f"\nАдрес обращения — {address.strip().rstrip('.')}."
        return await self.post("ticket", f"{call_url}/ticket", {
            "department": department,
            "confirmation_message_id": message_id,
            "handoff": {
                "ticket_id": saved["ticket_id"],
                "customer_request": draft["spoken_description"],
                "summary": draft["spoken_description"],
                "customer_report": description,
                "verified_facts": draft.get("verified_facts", []),
                "actions_taken": draft.get("actions_taken", []),
                "open_question": draft.get("open_question", ""),
                "secondary_questions": draft.get("unresolved_questions", []),
                "confirmed_at": confirmed_at,
            },
        }, **({"durable": True} if durable else {}))

    async def request_operator(self, call_id, saved):
        department = CORE_DEPARTMENTS.get(saved["department"])
        if department is None:
            log.warning("IRIS CORE handoff: no department mapping")
            return None
        return await self.post("handoff", f"{self.call_url(call_id)}/handoff", {
            "event_id": f"handoff:{saved['ticket_id']}",
            "department": department,
            "category": CORE_SPECIALIZATIONS[saved["department"]],
        })

    async def commands(self, call_id):
        return await self.request("GET", "commands", f"{self.call_url(call_id)}/commands", response_type=list)

    async def assignment_result(self, call_id, assignment_id, connected):
        action = "connected" if connected else "failed"
        assignment = quote(assignment_id, safe="")
        return await self.post(action, f"{self.call_url(call_id)}/assignments/{assignment}/{action}")

    async def acknowledge(self, call_id, command_id):
        command = quote(command_id, safe="")
        return await self.post("ack", f"{self.call_url(call_id)}/commands/{command}/ack")
