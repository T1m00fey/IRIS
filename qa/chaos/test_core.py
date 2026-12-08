import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from time import monotonic
from uuid import uuid4

from stand import API, OPERATOR, TOKEN, VOICE, local_core, open_local


def burst(count, action):
    gate = Barrier(count, timeout=10)

    def worker(index):
        gate.wait()
        return action(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(worker, range(count)))


class CoreChaos(unittest.TestCase):
    def setUp(self):
        self.core = self.enterContext(local_core())
        self.manager = self.core.login("manager")
        self.operator = self.core.login("operator")

    def request(self, method, path, payload=None, *, headers=None, expected=200):
        status, body, _ = self.core.request(method, path, payload=payload, headers=headers)
        self.assertEqual(status, expected, f"{method} {path}: {body!r}")
        return body

    def voice(self, path, payload=None, *, method="POST", expected=200):
        return self.request(method, VOICE + path, payload, headers={"Authorization": "Bearer " + TOKEN}, expected=expected)

    def new_call(self):
        call = self.voice("/calls", {"provider_call_id": "asterisk:qa-" + uuid4().hex})
        path = "/calls/" + call["id"]
        self.assertEqual(self.voice(path + "/connected")["status"], "active")
        return call["id"], path

    def test_concurrent_registration_and_transcript_replay(self):
        payload = {"provider_call_id": "qa-duplicate-registration"}
        call_ids = burst(24, lambda _: self.voice("/calls", payload)["id"])
        self.assertEqual(len(set(call_ids)), 1)
        path = "/calls/" + call_ids[0]
        self.voice(path + "/connected")
        message = {"event_id": "qa-replayed-message", "speaker": "customer", "text": "Synthetic transcript"}
        replies = burst(24, lambda _: self.voice(path + "/messages", message)["id"])
        self.assertEqual(len(set(replies)), 1)
        self.voice(path + "/messages", {**message, "text": "Different content"}, expected=409)
        persisted = self.request("GET", API + path + "/messages", headers=self.manager)
        self.assertEqual([row["id"] for row in persisted], [replies[0]])
        with closing(sqlite3.connect(self.core.database)) as db:
            events = db.execute("SELECT type, count(*) FROM operation_events WHERE call_id=? GROUP BY type", (call_ids[0],))
            self.assertEqual(dict(events), {"call.started": 1, "call.connected": 1, "call.transcript": 1})

    def test_simultaneous_accept_and_decline_keep_one_transition(self):
        _, path = self.new_call()
        self.request("PATCH", OPERATOR + "/status", {"status": "available"}, headers=self.operator)
        self.voice(path + "/handoff", {"event_id": "offer", "department": "technical_support"})
        offer = self.voice(path + "/assignment", method="GET")
        url = OPERATOR + "/assignments/" + offer["id"]
        sessions = [self.operator, self.core.login("operator")]
        outcomes = burst(2, lambda index: self.core.request(
            "POST", url + ("/accept", "/decline")[index], headers=sessions[index],
        ))
        self.assertEqual(sorted(result[0] for result in outcomes), [200, 409])
        commands = self.voice(path + "/commands", method="GET")
        self.assertEqual([row["kind"] for row in commands], ["connect"] if outcomes[0][0] == 200 else [])
        ended = self.voice(path + "/finish", {"status": "completed", "outcome": "unresolved"})
        self.assertEqual(ended["status"], "completed")
        self.assertIsNone(self.voice(path + "/assignment", method="GET"))

    def test_distinct_tickets_remain_consistent_under_parallel_manager_writes(self):
        tickets = self.request("GET", API + "/tickets?status=queued&limit=12", headers=self.manager)["items"]
        self.assertGreaterEqual(len(tickets), 2)
        other_session = self.core.login("manager")
        started = monotonic()
        replies = burst(len(tickets), lambda index: self.request(
            "PATCH", API + "/tickets/" + tickets[index]["id"],
            {"status": "in_progress", "expected_queued_at": tickets[index]["queued_at"]},
            headers=(self.manager, other_session)[index % 2],
        ))
        print(f"\n{len(tickets)} simultaneous ticket writes in {monotonic() - started:.3f} s", flush=True)
        self.assertEqual({row["status"] for row in replies}, {"in_progress"})
        for row in tickets:
            saved = self.request("GET", API + "/tickets/" + row["id"], headers=self.manager)
            self.assertEqual(saved["status"], "in_progress")

    def test_two_employees_cannot_claim_the_same_ticket(self):
        path = API + "/contact-center/cases/T-1047"
        with closing(sqlite3.connect(self.core.database)) as db, db:
            db.execute("UPDATE employees SET department='technical_support' WHERE id='operator_2'")
        # Service bearer tokens are generated for these two synthetic employee IDs.
        self.core.env["IRIS_OPERATOR_TOKENS"] = json.dumps({"qa-one": "operator_1", "qa-two": "operator_2"})
        self.core.stop()
        self.core.start()
        tokens = ("qa-one", "qa-two")
        replies = burst(2, lambda index: self.core.request(
            "POST", path + "/claim", headers={"Authorization": "Bearer " + tokens[index]},
        ))
        self.assertEqual(sorted(status for status, _, _ in replies), [200, 404])
        winner = "operator_1" if replies[0][0] == 200 else "operator_2"
        saved = self.request("GET", API + "/tickets/T-1047", headers=self.manager)
        self.assertEqual((saved["status"], saved["assigned_employee_id"]), ("in_progress", winner))

    def test_write_recovers_after_sqlite_writer_lock_is_released(self):
        _, path = self.new_call()
        message = {"event_id": "locked-write", "speaker": "customer", "text": "Synthetic lock retry"}
        with closing(sqlite3.connect(self.core.database)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.request("GET", "/health")
            status, _, headers = self.core.request("POST", VOICE + path + "/messages", payload=message,
                                                   headers={"Authorization": "Bearer " + TOKEN})
            self.assertEqual(status, 503)
            self.assertTrue(headers.get("Retry-After"))
            db.rollback()
        self.assertEqual(self.request("GET", API + path + "/messages", headers=self.manager), [])
        saved = self.voice(path + "/messages", message)
        self.assertEqual(self.voice(path + "/messages", message)["id"], saved["id"])

    def test_late_connected_receipt_keeps_finished_call_terminal(self):
        _, path = self.new_call()
        payload = {"event_id": "handoff", "department": "technical_support"}
        self.request("PATCH", OPERATOR + "/status", {"status": "available"}, headers=self.operator)
        self.voice(path + "/handoff", payload)
        offer = self.voice(path + "/assignment", method="GET")
        assignment_path = f"/assignments/{offer['id']}"
        self.request("POST", OPERATOR + assignment_path + "/accept", headers=self.operator)
        self.voice(path + "/finish", {"status": "completed", "outcome": "unresolved"})
        self.voice(path + assignment_path + "/connected", expected=409)
        self.assertEqual(self.voice(path + "/connected")["status"], "completed")
        self.assertEqual(self.voice(path + "/commands", method="GET"), [])

    def test_validation_boundaries_leave_no_partial_transcript(self):
        _, path = self.new_call()
        valid = {"event_id": "boundary", "speaker": "customer", "text": "я" * 20000}
        for bad in ({"text": " "}, {"text": "я" * 20001}, {"speaker": "unknown"},
                    {"event_id": "x" * 256}, {"created_at": "2026-12-01T12:00:00"}):
            with self.subTest(fields=list(bad)):
                self.voice(path + "/messages", {**valid, **bad}, expected=422)
        self.assertEqual(self.request("GET", API + path + "/messages", headers=self.manager), [])
        self.assertEqual(self.voice(path + "/messages", valid)["text"], valid["text"])
        for query in ("limit=0", "limit=101", "offset=-1"):
            self.request("GET", API + "/calls?" + query, headers=self.manager, expected=422)

    def test_delayed_transcript_is_displayed_in_speech_order(self):
        _, path = self.new_call()
        for event_id, speaker, message, timestamp in (
            ("answer", "assistant", "Synthetic answer", "2026-12-01T12:00:02Z"),
            ("question", "customer", "Synthetic question", "2026-12-01T12:00:01Z"),
            ("clarification", "customer", "Synthetic clarification", "2026-12-01T12:00:01Z"),
        ):
            self.voice(path + "/messages", {
                "event_id": event_id, "speaker": speaker, "text": message, "created_at": timestamp,
            })
        messages = self.request("GET", API + path + "/messages", headers=self.manager)
        self.assertEqual([row["text"] for row in messages],
                         ["Synthetic question", "Synthetic clarification", "Synthetic answer"])

    def test_restart_recovers_persisted_command_and_sse_backlog(self):
        call_id, path = self.new_call()
        self.request("PATCH", OPERATOR + "/status", {"status": "available"}, headers=self.operator)
        self.voice(path + "/handoff", {"event_id": "offer", "department": "technical_support"})
        offer = self.voice(path + "/assignment", method="GET")
        self.request("POST", OPERATOR + f"/assignments/{offer['id']}/accept", headers=self.operator)
        command, = self.voice(path + "/commands", method="GET")
        with closing(sqlite3.connect(self.core.database)) as db:
            cursor, = db.execute("SELECT max(id) FROM operation_events").fetchone()
        self.core.stop(crash=True)
        self.core.start()
        self.assertEqual(self.voice(path + "/commands", method="GET"), [command])
        self.voice(path + f"/assignments/{offer['id']}/connected")
        self.assertEqual(self.voice(path + "/commands", method="GET"), [])
        with open_local(self.core.url + API + "/events", headers={**self.manager, "Last-Event-ID": str(cursor)}) as stream:
            self.assertEqual(stream.readline().strip(), b"retry: 2000")
            self.assertEqual(stream.readline(), b"\n")
            event_id = int(stream.readline().split(b":", 1)[1])
            self.assertGreater(event_id, cursor)
            self.assertEqual(stream.readline().strip(), b"event: change")
            event = json.loads(stream.readline().split(b":", 1)[1])
            self.assertEqual((event["type"], event["call_id"]), ("assignment.connected", call_id))

    def test_long_call_keeps_all_messages_and_expires_old_session(self):
        call_id, path = self.new_call()
        with closing(sqlite3.connect(self.core.database)) as db, db:
            db.execute("UPDATE calls SET started_at=datetime('now','-3 hours'), connected_at=datetime('now','-3 hours') WHERE id=?", (call_id,))
        for group in range(8):
            burst(16, lambda index: self.voice(path + "/messages", {
                "event_id": f"message-{group}-{index}", "speaker": "customer", "text": f"Synthetic {group}-{index}",
            }))
        ended = self.voice(path + "/finish", {"status": "completed", "outcome": "unresolved"})
        self.assertGreaterEqual(ended["duration_seconds"], 3 * 3600)
        messages = self.request("GET", API + path + "/messages", headers=self.manager)
        self.assertEqual(len({message["id"] for message in messages}), 128)
        with closing(sqlite3.connect(self.core.database)) as db, db:
            db.execute("UPDATE auth_sessions SET expires_at=datetime('now','-1 second')")
        self.request("GET", API + "/auth/me", headers=self.manager, expected=401)
        self.request("GET", API + "/auth/me", headers=self.core.login("manager"))

    def test_parallel_managers_cannot_overwrite_a_committed_transfer_with_stale_form(self):
        ticket = self.request("GET", API + "/tickets?status=queued&limit=1", headers=self.manager)["items"][0]
        path = API + "/tickets/" + ticket["id"]
        other = self.core.login("manager")
        self.assertEqual(self.request("GET", path, headers=other)["department"], ticket["department"])
        department = "billing" if ticket["department"] != "billing" else "technical_support"
        payload = {"expected_queued_at": ticket["queued_at"]}
        self.request("PATCH", path, {**payload, "department": department}, headers=self.manager)
        status, stale, _ = self.core.request("PATCH", path, payload={**payload, "status": "in_progress"}, headers=other)
        current = self.request("GET", path, headers=self.manager)
        self.assertEqual((status, current["status"]), (409, "queued"),
                         f"Stale form advanced a transferred ticket: {stale!r}")
        self.assertEqual(current["department"], department)
        self.request("PATCH", path, {"status": "in_progress", "expected_queued_at": current["queued_at"]}, headers=other)
