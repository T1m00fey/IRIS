import asyncio
import json
import logging
import os
import time
import uuid
from hashlib import sha256
from pathlib import Path

from core_client import DeliveryError


log = logging.getLogger("iris")


def write_event(path, data):
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)
    if os.name == "posix":
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


class CallJournal:
    def __init__(self, directory):
        self.directory = directory

    def write(self, name, data):
        path = self.directory / f"{name}.json"
        write_event(path, data)
        return path

    def message(self, data):
        return self.write(f"2-{time.time_ns():020d}-{uuid.uuid4().hex}-message", data)

    def ticket(self, saved):
        draft = saved["draft"]
        fields = ("description", "spoken_description", "verified_facts", "actions_taken",
                  "open_question", "unresolved_questions")
        return self.write("3-ticket", {
            "saved": {key: saved[key] for key in ("ticket_id", "department")},
            "draft": {key: draft[key] for key in fields if key in draft},
            "confirmation": saved["confirmation"],
        })


class CallOutbox:
    def __init__(self, path, core):
        self.path = Path(path)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.core = core
        self.active = set()
        self.pending = {start.parent.name for start in self.path.glob("*/0-start.json")}
        self.rejected = sum(1 for _ in self.path.glob("*/*.rejected"))
        self.healthy = True
        self.delivery_failures = set()

    def begin(self, provider_call_id, phone):
        call_id = "call_" + sha256(provider_call_id.encode()).hexdigest()
        directory = self.path / call_id
        directory.mkdir(mode=0o700, exist_ok=True)
        journal = CallJournal(directory)
        if not (directory / "0-start.json").exists():
            for stale in directory.glob("*.json"):
                stale.unlink()
            journal.write("0-start", self.core.registration(provider_call_id, phone))
        self.pending.add(call_id)
        self.active.add(call_id)
        return journal

    def release(self, journal):
        self.active.discard(journal.directory.name)

    async def replay(self, call_id):
        directory = self.path / call_id
        journal = CallJournal(directory)
        start = directory / "0-start.json"
        connected = (directory / "1-connected.json").exists()
        finish = directory / "4-finish.json"
        if not finish.exists():
            journal.write("4-finish", {"status": "failed" if connected else "abandoned", "outcome": "unknown"})
        url = self.core.call_url(call_id)
        for event in sorted(directory.glob("*.json")):
            payload = json.loads(event.read_text(encoding="utf-8"))
            action = event.stem.rsplit("-", 1)[-1]
            try:
                if action == "ticket":
                    confirmation = payload["confirmation"]
                    await self.core.save_ticket(call_id, payload["saved"], payload["draft"],
                                                confirmation["item_id"], confirmation["text"], durable=True)
                else:
                    endpoint = {"start": self.core.calls_url, "message": f"{url}/messages"}.get(action, f"{url}/{action}")
                    receipt = await self.core.post(action, endpoint, payload, durable=True)
                    if action == "start" and receipt.get("id") != call_id:
                        raise DeliveryError("invalid call receipt", retryable=True)
            except DeliveryError as error:
                if error.retryable or action in {"start", "connected", "finish"}:
                    raise
                event.replace(event.with_suffix(".rejected"))
                self.rejected += 1
                log.error("IRIS outbox rejected call=%s action=%s status=%s", call_id, action, error)
            else:
                # Keep lifecycle preconditions until finish is acknowledged.
                if action in {"message", "ticket"}:
                    event.unlink()
        start.unlink()
        self.pending.discard(call_id)
        self.delivery_failures.discard(call_id)
        for path in directory.iterdir():
            if path.suffix in {".json", ".tmp"}:
                path.unlink()
        if not any(directory.iterdir()):
            directory.rmdir()
        log.info("IRIS outbox delivered call=%s pending=%s", call_id, len(self.pending))

    async def run(self):
        while True:
            for call_id in sorted(self.pending - self.active):
                try:
                    await self.replay(call_id)
                except (DeliveryError, OSError, ValueError, KeyError, TypeError) as error:
                    self.delivery_failures.add(call_id)
                    reason = str(error) if isinstance(error, DeliveryError) else type(error).__name__
                    log.warning("IRIS outbox pending call=%s reason=%s", call_id, reason)
            await asyncio.sleep(3)
