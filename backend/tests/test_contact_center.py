import json
import os
import sqlite3
import subprocess
import sys
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hmac import digest
from pathlib import Path
from socket import socket
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from unittest import TestCase
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect


APP_ROOT = Path(__file__).resolve().parents[2]
CONTACT_CENTER = "/api/v1/contact-center"
VOICE = "/api/v1/voice"
OPERATOR = "test-operator-1"
OTHER_OPERATOR = "test-operator-2"
CONNECTION_OPERATOR = "test-operator-3"
VOICE_TOKEN = "test-voice-worker"
CRM_VOICE_TOKEN = "isolated-security-test-service-token"
TEST_GRANT_KEY = bytes(range(32))
CRM_FIELDS = ["balance_kopecks", "tariff_name", "latest_payment_status", "service_outage", "active_incidents"]
DEPARTMENT = "technical_support"


SERVER_SCRIPT = """
import sys
from threading import Thread
from uvicorn import Config, Server

server = Server(Config('app.main:app', host='127.0.0.1', port=int(sys.argv[1])))

def stop_on_eof():
    sys.stdin.read()
    server.should_exit = True

Thread(target=stop_on_eof, daemon=True).start()
server.run()
"""


class ContactCenterTest(TestCase):
    def setUp(self):
        test_data = APP_ROOT / '.qa-venv-data'
        test_data.mkdir(exist_ok=True)
        self.directory = Path(self.enterContext(TemporaryDirectory(dir=test_data)))
        self.database = self.directory / "contact-center.sqlite3"
        self.env = {
            **os.environ,
            "DATABASE_PATH": str(self.database),
            "PYTHONPATH": str(APP_ROOT / "backend"),
            "IRIS_CONTACT_CENTER": "1",
            "IRIS_DEMO": "1",
            "IRIS_OPERATOR_TOKENS": json.dumps({
                OPERATOR: "operator_1", OTHER_OPERATOR: "operator_2", CONNECTION_OPERATOR: "operator_3",
            }),
            "IRIS_VOICE_TOKEN": VOICE_TOKEN,
            "IRIS_VOICE_PROVIDER_GRANT_KEY": "",
            "IRIS_VOICE_ACCOUNT_MODE": "synthetic",
            "IRIS_VOICE_ACCOUNT_FIELDS": "balance_kopecks,tariff_name,latest_payment_status,service_outage,active_incidents",
            "IRIS_ASSIGNMENT_TIMEOUT_SECONDS": "15",
            "IRIS_CONNECTION_TIMEOUT_SECONDS": "15",
        }
        setup = subprocess.run(
            [sys.executable, "-m", "app.core.contact_center.initialize"], cwd=APP_ROOT, env=self.env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(setup.returncode, 0, setup.stdout + setup.stderr)
        self.call_contexts = {}
        self.process = None
        self.addCleanup(self.stop_api)
        self.start_api()

    def start_api(self):
        with socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.log_file = self.directory / "api.log"
        with self.log_file.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-c", SERVER_SCRIPT, str(port)], cwd=APP_ROOT, env=self.env,
                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
            )
        deadline = monotonic() + 12
        while self.process.poll() is None and monotonic() < deadline:
            try:
                self.request("GET", "/health")
            except URLError:
                sleep(0.05)
            else:
                return
        self.fail(self.log_file.read_text(encoding="utf-8", errors="replace"))

    def stop_api(self):
        if self.process is None:
            return
        process, self.process = self.process, None
        # EOF reaches the interpreter on Windows even when python.exe starts through a venv launcher.
        process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def open_request(self, path, *, method="GET", token=None, payload=None, headers=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        request = Request(self.base_url + path, method=method, headers=headers, data=data)
        return build_opener(ProxyHandler({})).open(request, timeout=5)

    def request(self, method, path, *, token=None, payload=None, expected=200, headers=None):
        try:
            response = self.open_request(path, method=method, token=token, payload=payload, headers=headers)
        except HTTPError as error:
            response = error
        with response:
            body = response.read()
            if response.code != expected:
                diagnosis = f"{method} {path}: {body.decode('utf-8')}"
                if response.code >= 500:
                    lines = self.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    diagnosis += "\n" + "\n".join(lines[-60:])
                self.assertEqual(response.code, expected, diagnosis)
            return json.loads(body) if body else None

    def operator(self, method, path, *, token=OPERATOR, **kwargs):
        return self.request(method, CONTACT_CENTER + path, token=token, **kwargs)

    def voice(self, method, path, *, token=VOICE_TOKEN, headers=None, **kwargs):
        headers = dict(headers or {})
        if path.startswith("/calls/"):
            context = self.call_contexts.get(path.split("/")[2])
            if context:
                headers.setdefault("X-IRIS-Call-Context", context)
        result = self.request(method, VOICE + path, token=token, headers=headers, **kwargs)
        if method == "POST" and path == "/calls" and kwargs.get("expected", 200) == 200:
            self.call_contexts[result["id"]] = result.pop("context_token")
        return result

    def test_voice_search_refines_ambiguous_matches_and_isolates_calls(self):
        call = self.voice("POST", "/calls", payload={
            "provider_call_id": "identification-first", "caller_phone": "+70000000046",
        })
        path = "/calls/" + call["id"]
        self.assertIsNone(call["customer_id"])
        connected = self.voice("POST", path + "/connected")
        self.assertEqual(connected["customer_lookup"], {"status": "needs_clarification"})
        self.voice("GET", path + "/account", expected=409)
        other, other_path = self.start_call("identification-second")
        self.voice("POST", path + "/customer-search", headers={
            "X-IRIS-Call-Context": self.call_contexts[other["id"]],
        }, payload={}, expected=403)
        self.voice("POST", path + "/customer-search", payload={}, token=None, expected=401)
        for criteria, status in [
            ({"phone": "8 (000) 000-00-46"}, "needs_clarification"),
            ({"full_name": "мария смирнова"}, "needs_clarification"),
            ({"use_incoming_phone": True, "account_number": "100042"}, "not_found"),
            ({"use_incoming_phone": True, "account_number": "100047"}, "matched"),
            ({"address": "Санкт-Петербург, наб. Тренировочная, д. 40", "apartment": "304"}, "matched"),
        ]:
            with self.subTest(criteria=criteria):
                result = self.voice("POST", path + "/customer-search", payload=criteria)
                self.assertEqual(result, {"status": status})
        self.assertEqual(self.voice("POST", path + "/connected")["customer_lookup"], {"status": "matched"})
        self.assertEqual(self.voice("GET", path + "/account?field=balance_kopecks"), {
            "data_source": "synthetic", "balance_kopecks": 18000,
        })
        self.voice("GET", other_path + "/account", expected=409)
        self.assertEqual(self.voice("POST", path + "/customer-search", payload={}), {"status": "needs_clarification"})
        self.voice("GET", path + "/account", expected=409)
        self.finish(path)
        self.voice("GET", path + "/account", expected=409)
        self.voice("POST", path + "/customer-search", payload={}, expected=409)

    def test_synthetic_account_disclosure_ignores_working_crm_and_applies_allowlist(self):
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE accounts SET balance_kopecks=1234567 WHERE number='100042'")
            db.execute("UPDATE payments SET status='failed' WHERE account_number='100042'")
        _, path = self.start_call("synthetic-policy", caller_phone="+7 (000) 000-00-42")
        self.assertEqual(self.voice("GET", path + "/account"), {
            "data_source": "synthetic", "balance_kopecks": 45000, "tariff_name": "Домашний 200",
            "latest_payment_status": "credited", "service_outage": True,
            "active_incidents": [{"title": "Повреждение линии связи", "status": "open",
                                  "estimated_resolution_at": "2026-11-27T15:30:00Z"}],
        })
        _, unpaid = self.start_call("synthetic-no-payments")
        self.voice("POST", unpaid + "/customer-search", payload={"account_number": "100048"})
        self.assertEqual(self.voice("GET", unpaid + "/account?field=latest_payment_status")["latest_payment_status"],
                         "no_payments")
        self.stop_api()
        self.env["IRIS_VOICE_ACCOUNT_FIELDS"] = "tariff_name"
        self.start_api()
        self.assertEqual(self.voice("GET", path + "/account"), {
            "data_source": "synthetic", "tariff_name": "Домашний 200",
        })
        denied = self.voice("GET", path + "/account?field=balance_kopecks", expected=403)
        self.assertEqual(denied["next_action"], "handoff_to_specialist")

    def restart_with_default_crm_policy(self, *, grant_key=TEST_GRANT_KEY):
        self.stop_api()
        self.env["IRIS_DEMO"] = "0"
        self.env.pop("IRIS_VOICE_ACCOUNT_MODE", None)
        self.env.pop("IRIS_VOICE_ACCOUNT_FIELDS", None)
        self.env["IRIS_VOICE_TOKEN"] = CRM_VOICE_TOKEN
        self.env["IRIS_VOICE_PROVIDER_GRANT_KEY"] = grant_key.hex()
        self.start_api()

    def start_crm_call(self, provider_id, caller_phone=None):
        call = self.voice("POST", "/calls", token=CRM_VOICE_TOKEN, payload={
            "provider_call_id": provider_id, "caller_phone": caller_phone,
        })
        path = "/calls/" + call["id"]
        connected = self.voice("POST", path + "/connected", token=CRM_VOICE_TOKEN)
        return path, connected["customer_lookup"]

    def crm_grant(self, path, **claims):
        now = int(time())
        payload = urlsafe_b64encode(json.dumps({
            "call_id": path.rsplit("/", 1)[-1], "customer_id": "customer_100042", "account_number": "100042",
            "fields": CRM_FIELDS, "iat": now, "exp": now + 120, **claims,
        }).encode()).rstrip(b"=")
        signature = digest(TEST_GRANT_KEY, b"iris:voice:crm-read:v1:" + payload, "sha256").hex()
        return {"X-IRIS-Provider-Grant": f"{payload.decode()}.{signature}"}

    def test_crm_returns_current_values_with_provider_grant_and_default_field_policy(self):
        self.restart_with_default_crm_policy()
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE accounts SET balance_kopecks=1234567 WHERE number='100042'")
            db.execute("UPDATE tariffs SET name='Тестовый тариф CRM' WHERE id='home_200'")
            db.execute("UPDATE payments SET status='failed' WHERE account_number='100042'")
            db.execute("UPDATE incidents SET estimated_resolution_at='2026-12-02 18:30:00' WHERE id='NET-102'")
        path, lookup = self.start_crm_call("crm-entitled", caller_phone="+70000000042")
        self.assertEqual(lookup, {"status": "matched"})
        grant = self.crm_grant(path)
        self.assertEqual(self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=grant), {
            "data_source": "crm", "balance_kopecks": 1234567, "tariff_name": "Тестовый тариф CRM",
            "latest_payment_status": "failed", "service_outage": True,
            "active_incidents": [{"title": "Повреждение линии связи", "status": "open",
                                  "estimated_resolution_at": "2026-12-02T18:30:00Z"}],
        })
        self.assertEqual(self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=self.crm_grant(
            path, fields=["tariff_name"],
        )), {"data_source": "crm", "tariff_name": "Тестовый тариф CRM"})
        self.stop_api()
        self.env["IRIS_VOICE_ACCOUNT_FIELDS"] = "balance_kopecks,tariff_name"
        self.start_api()
        self.assertEqual(self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=grant), {
            "data_source": "crm", "balance_kopecks": 1234567, "tariff_name": "Тестовый тариф CRM",
        })
        self.voice("GET", path + "/account?field=latest_payment_status", token=CRM_VOICE_TOKEN, headers=grant,
                   expected=403)
        self.voice("POST", path + "/finish", token=CRM_VOICE_TOKEN,
                   payload={"status": "completed", "outcome": "unresolved"})
        self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=grant, expected=409)

    def test_crm_search_alone_does_not_grant_account_access(self):
        self.restart_with_default_crm_policy(grant_key=b"")
        path, lookup = self.start_crm_call("crm-unverified", caller_phone="+70000000042")
        self.assertEqual(lookup, {"status": "matched"})
        denied = self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, expected=403)
        self.assertEqual(denied["next_action"], "handoff_to_specialist")
        match = self.voice("POST", path + "/customer-search", token=CRM_VOICE_TOKEN, payload={
            "full_name": "Анна Петрова", "address": "Санкт-Петербург, ул. Модельная, д. 12", "account_number": "100042",
        })
        self.assertEqual(match, {"status": "matched"})
        self.assertEqual(self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, expected=403), denied)
        self.assertEqual(self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=self.crm_grant(path),
                                    expected=403), denied)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT customer_id, account_number FROM calls WHERE id=?", (path.split('/')[-1],))
                             .fetchone(), (None, None))

    def test_crm_provider_grant_is_limited_to_current_call_customer_and_account(self):
        self.restart_with_default_crm_policy()
        path, lookup = self.start_crm_call("crm-ambiguous", caller_phone="+70000000046")
        self.assertEqual(lookup, {"status": "needs_clarification"})
        other_path, _ = self.start_crm_call("crm-other-call", caller_phone="+70000000046")
        criteria = {"use_incoming_phone": True, "account_number": "100047"}
        claims = {"customer_id": "customer_100046", "account_number": "100047"}
        grant = self.crm_grant(path, **claims)
        self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=grant, expected=409)
        for call_path in (path, other_path):
            self.assertEqual(self.voice("POST", call_path + "/customer-search", token=CRM_VOICE_TOKEN,
                                       payload=criteria), {"status": "matched"})
        self.voice("GET", other_path + "/account", token=CRM_VOICE_TOKEN, headers=grant, expected=403)
        value = grant["X-IRIS-Provider-Grant"]
        invalid_signature = {"X-IRIS-Provider-Grant": value[:-1] + ("0" if value[-1] != "0" else "1")}
        self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=invalid_signature, expected=403)
        for changed in ({"customer_id": "customer_100042"}, {"account_number": "100046"},
                        {"iat": int(time()) - 120, "exp": int(time()) - 1}, {"exp": int(time()) + 600}):
            self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, expected=403,
                       headers=self.crm_grant(path, **(claims | changed)))
        self.assertEqual(self.voice("GET", path + "/account?field=balance_kopecks", token=CRM_VOICE_TOKEN,
                                    headers=grant), {"data_source": "crm", "balance_kopecks": 18000})
        self.voice("POST", path + "/customer-search", token=CRM_VOICE_TOKEN,
                   payload={"use_incoming_phone": True, "account_number": "100046"})
        self.voice("GET", path + "/account", token=CRM_VOICE_TOKEN, headers=grant, expected=403)

    def test_previous_schema_keeps_existing_links_without_granting_voice_access(self):
        call, path = self.start_call("previous-identity-schema")
        self.stop_api()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("ALTER TABLE calls DROP COLUMN voice_lookup")
            db.execute("ALTER TABLE calls ADD COLUMN identity_confirmed_at DATETIME")
            db.execute(
                "UPDATE calls SET customer_id=?, account_number=?, identity_confirmed_at=CURRENT_TIMESTAMP WHERE id=?",
                ("customer_100042", "100042", call["id"]),
            )
        migration = subprocess.run(
            [sys.executable, "-m", "app.core.contact_center.initialize"], cwd=APP_ROOT, env=self.env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(migration.returncode, 0, migration.stderr)
        self.start_api()
        self.voice("GET", path + "/account", expected=409)
        result = self.request("GET", "/api/v1" + path, headers=self.browser_session("manager"))
        self.assertEqual(result["account_number"], "100042")

    def test_validation_omits_submitted_values(self):
        result = self.request("POST", "/api/v1/auth/login", payload={"username": "manager", "password": []},
                              expected=422)
        self.assertEqual(set(result), {"detail"})

    def test_login_request_budget_counts_rejected_input_on_the_http_route(self):
        self.stop_api()
        self.env["IRIS_LOGIN_IP_REQUESTS_PER_MINUTE"] = "2"
        self.start_api()
        path = "/api/v1/auth/login"
        for _ in range(2):
            self.request("POST", path, payload={}, expected=422)
        with self.assertRaises(HTTPError) as refused:
            self.open_request(path, method="POST", payload={"username": "manager", "password": "iris-manager"})
        with refused.exception as response:
            self.assertEqual(response.code, 429)
            self.assertGreater(int(response.headers["Retry-After"]), 0)
        self.request("GET", "/api/v1/auth/me", expected=401)

    def test_sse_stream_limit_and_role_revocation(self):
        manager = self.browser_session("manager")
        path = "/api/v1/events"
        self.request("GET", path, headers={**manager, "Origin": "https://unrelated.example"}, expected=403)
        with ExitStack() as stack:
            streams = [stack.enter_context(self.open_request(path, headers=manager)) for _ in range(4)]
            for stream in streams:
                self.assertEqual(stream.readline(), b"retry: 2000\n")
                self.assertEqual(stream.readline(), b"\n")
            self.request("GET", path, headers=manager, expected=429)
            with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
                db.execute("UPDATE auth_users SET role = 'operator' WHERE username = 'manager'")
            for stream in streams:
                self.assertEqual(stream.readline(), b"")

    def test_api_caps_request_size(self):
        result = self.request("POST", "/api/v1/auth/login", payload={"password": "a" * 131_072}, expected=413)
        self.assertEqual(set(result), {"detail"})

    def test_audio_requires_correct_origin_and_owner(self):
        self.stop_api()
        self.env["IRIS_BROWSER_AUDIO_UPSTREAM"] = self.base_url
        self.start_api()
        _, path = self.start_call("provider/audio-authorization")
        self.handoff(path)
        offer = self.voice("GET", path + "/assignment")
        operator = self.browser_session("operator")
        manager = self.browser_session("manager")
        socket_url = self.base_url.replace("http:", "ws:") + "/iris-audio/" + offer["id"]

        def denied(origin, headers):
            with self.assertRaises(InvalidStatus) as failure:
                with connect(socket_url, origin=origin, additional_headers=headers, proxy=None, open_timeout=3):
                    self.fail("Audio upgrade succeeded without authorization")
            self.assertEqual(failure.exception.response.status_code, 403)

        denied(self.base_url, operator)
        self.accept(offer)
        denied(self.base_url, manager)
        denied("https://unrelated.example", operator)
        denied(None, operator)

    def test_legacy_identity_migration_preserves_crm_and_history(self):
        call, path = self.start_call("asterisk:legacy-migration")
        finished, finished_path = self.start_call("asterisk:legacy-finished")
        self.finish(finished_path)
        self.stop_api()
        marker = "synthetic-migration-marker"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("ALTER TABLE calls DROP COLUMN voice_lookup")
            db.execute("CREATE TABLE account_voice_pins (account_number TEXT, password_hash TEXT)")
            db.execute("INSERT INTO account_voice_pins VALUES (?, ?)", ("100042", marker))
            for call_id in (call["id"], finished["id"]):
                db.execute("UPDATE calls SET customer_id='customer_100042', account_number='100042' WHERE id=?", (call_id,))
        for _ in range(2):
            migration = subprocess.run(
                [sys.executable, "-m", "app.core.contact_center.initialize"], cwd=APP_ROOT, env=self.env,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            )
            self.assertEqual(migration.returncode, 0, migration.stderr)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='account_voice_pins'").fetchone())
            self.assertEqual(db.execute("SELECT account_number FROM calls WHERE id=?", (call["id"],)).fetchone(), (None,))
            self.assertEqual(db.execute("SELECT account_number FROM calls WHERE id=?", (finished["id"],)).fetchone(), ("100042",))
        self.assertNotIn(marker.encode(), self.database.read_bytes())
        self.start_api()
        self.voice("GET", path + "/account", expected=409)

    def browser_session(self, role):
        with self.open_request("/api/v1/auth/login", method="POST", payload={
            "username": role, "password": f"iris-{role}",
        }) as response:
            self.assertEqual(json.load(response)["role"], role)
            return {"Cookie": response.headers["Set-Cookie"].split(";", 1)[0]}

    def start_call(self, provider_id, caller_phone=None):
        call = self.voice("POST", "/calls", payload={"provider_call_id": provider_id, "caller_phone": caller_phone})
        call_path = "/calls/" + call["id"]
        self.assertEqual(self.voice("POST", call_path + "/connected")["phase"], "ai_active")
        return call, call_path

    def handoff(self, call_path, **kwargs):
        return self.voice("POST", call_path + "/handoff", payload={
            "event_id": "handoff", "department": DEPARTMENT, **kwargs,
        })

    def move_second_operator(self):
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE employees SET department = ?, updated_at = ? WHERE id = ?", (
                DEPARTMENT, "2026-11-27 10:00:00", "operator_2",
            ))
        self.operator("PATCH", "/profile/status", token=OTHER_OPERATOR, payload={"status": "available"})

    def accept(self, assignment, *, token=OPERATOR, expected=200):
        return self.operator("POST", f"/assignments/{assignment['id']}/accept", token=token, expected=expected)

    def finish(self, call_path, status="completed", outcome="unresolved"):
        return self.voice("POST", call_path + "/finish", payload={"status": status, "outcome": outcome})

    def test_voice_and_operator_lifecycle_with_crm_and_case(self):
        self.operator("GET", "/workspace", token=None, expected=401)
        self.operator("GET", "/workspace", token=None, headers={"Authorization": "Basic wrong"}, expected=401)
        self.operator("GET", "/workspace", token=VOICE_TOKEN, expected=401)
        self.voice("POST", "/calls", token=OPERATOR, payload={"provider_call_id": "rejected"}, expected=401)

        call, path = self.start_call("provider/lifecycle")
        repeated = self.voice("POST", "/calls", payload={"provider_call_id": "provider/lifecycle"})
        self.assertEqual(repeated["id"], call["id"])
        self.voice("GET", path + "/account", expected=409)
        self.assertEqual(self.voice("POST", path + "/customer-search", payload={"account_number": "100042"}),
                         {"status": "matched"})
        self.assertTrue(self.voice("GET", path + "/account")["service_outage"])

        message_input = {"event_id": "consent", "speaker": "customer", "text": "Да, передайте в поддержку."}
        message = self.voice("POST", path + "/messages", payload=message_input)
        self.assertEqual(self.voice("POST", path + "/messages", payload=message_input), message)
        self.voice("POST", path + "/messages", payload={**message_input, "text": "Нет."}, expected=409)
        summary_input = {"event_id": "summary", "summary": "Связь пропала после зачисления платежа."}
        self.assertEqual(self.voice("POST", path + "/summary", payload=summary_input)["summary"], summary_input["summary"])
        self.voice("POST", path + "/summary", payload=summary_input)
        self.handoff(path, priority="high")
        offer = self.voice("GET", path + "/assignment")
        self.assertEqual((offer["employee_id"], offer["state"]), ("operator_1", "offered"))
        self.handoff(path, priority="high")
        self.assertEqual(self.operator("GET", "/workspace")["assignment"]["id"], offer["id"])

        self.accept(offer, token=OTHER_OPERATOR, expected=404)
        self.operator("GET", path, token=OTHER_OPERATOR, expected=404)
        self.operator("GET", path + "/account", token=OTHER_OPERATOR, expected=404)
        self.voice("POST", path + f"/assignments/{offer['id']}/connected", expected=409)
        self.assertEqual(self.accept(offer)["state"], "accepted")
        self.assertEqual(self.operator("GET", path)["phase"], "operator_joining")
        self.operator("GET", path + "/account", expected=404)
        self.assertEqual(self.operator("GET", "/dashboard")["active_incidents"], [])

        commands = self.voice("GET", path + "/commands")
        self.assertEqual([command["kind"] for command in commands], ["connect"])
        command_path = path + f"/commands/{commands[0]['id']}/ack"
        ack = self.voice("POST", command_path)
        self.assertIsNotNone(ack["acknowledged_at"])
        self.assertEqual(self.voice("POST", command_path), ack)
        self.assertEqual(self.voice("GET", path + "/commands"), [])

        audio_path = path + f"/assignments/{offer['id']}/connected"
        connected = self.voice("POST", audio_path)
        self.assertEqual(connected["state"], "connected")
        self.assertEqual(self.voice("POST", audio_path), connected)
        self.assertEqual(self.operator("GET", path)["phase"], "with_operator")
        handoff = {
            "ticket_id": "T-CC-INTEGRATION", "customer_request": "Восстановить связь",
            "summary": summary_input["summary"], "customer_report": "Связь пропала после платежа.",
            "verified_facts": [], "open_question": "Когда восстановится связь?", "secondary_questions": [],
            "confirmed_at": datetime.now(timezone.utc).isoformat(),
        }
        ticket_input = {"handoff": handoff, "confirmation_message_id": message["id"],
                        "department": DEPARTMENT}
        ticket = self.voice("POST", path + "/ticket", payload=ticket_input)
        self.assertEqual(self.voice("POST", path + "/ticket", payload=ticket_input)["id"], ticket["id"])
        ended = self.finish(path)
        self.assertEqual((ended["status"], ended["phase"], ended["outcome"]), ("completed", None, "ticket_created"))
        self.assertEqual(self.finish(path, "failed"), ended)
        ticket_path = "/cases/" + ticket["id"]
        saved_case = self.operator("GET", ticket_path)
        self.assertEqual((saved_case["summary"], saved_case["status"]), (summary_input["summary"], "queued"))
        browser_case_path = "/api/v1/operator/tickets/" + ticket["id"]
        browser = self.browser_session("operator")
        case_context = self.request("GET", browser_case_path, headers=browser)
        self.assertEqual(case_context["ticket"]["id"], ticket["id"])
        self.assertEqual(case_context["handoff"]["summary"], summary_input["summary"])
        self.assertEqual(case_context["call_outcome"], "ticket_created")
        self.assertEqual(case_context["events"], self.operator("GET", ticket_path + "/events"))
        self.request("GET", "/api/v1/operator/tickets/T-1043", expected=404, headers=browser)
        self.operator("GET", ticket_path, token=OTHER_OPERATOR, expected=404)
        case_update = {"status": "in_progress"}
        self.operator("PATCH", ticket_path, token=OTHER_OPERATOR, payload=case_update, expected=404)
        updated_case = self.operator("PATCH", ticket_path, payload=case_update)
        self.assertEqual((updated_case["status"], updated_case["assigned_employee_id"]), ("in_progress", "operator_1"))
        self.assertEqual(self.operator("GET", "/profile")["status"], "available")
        self.operator("POST", "/profile/complete-wrap-up")
        self.assertEqual(self.operator("GET", "/profile")["status"], "available")
        self.assertEqual(self.request("POST", "/api/v1/operator/profile/complete-wrap-up", headers=browser)["status"], "available")

        customer_path = "/api/v1/customers/customer_100042"
        self.request("GET", customer_path, expected=401)
        self.request("GET", "/api/v1" + path, expected=401)
        self.request("GET", "/api/v1/events", expected=401)
        manager = self.browser_session("manager")
        before_restart = self.request("GET", customer_path, headers=manager)
        self.stop_api()
        self.env["IRIS_CONTACT_CENTER"] = "0"
        self.start_api()
        legacy_customer = self.request("GET", customer_path, headers=manager)
        self.assertEqual(legacy_customer, before_restart)
        browser = self.browser_session("operator")
        self.assertFalse(self.request("GET", "/api/v1/operator/workspace", headers=browser)["voice_available"])
        accept_path = f"/api/v1/operator/assignments/{offer['id']}/accept"
        self.request("POST", accept_path, expected=401)
        self.request("POST", accept_path, expected=503, headers=browser)

    def test_browser_operator_uses_session_scoped_core(self):
        browser = "/api/v1/operator"
        self.request("GET", browser + "/workspace", expected=401)
        manager = self.browser_session("manager")
        self.request("GET", browser + "/workspace", expected=403, headers=manager)
        headers = self.browser_session("operator")

        call, path = self.start_call("provider/browser-scope")
        customer_path = browser + "/customers/customer_100046"
        # Seed an existing internal association independently of caller lookup to exercise operator scoping.
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE calls SET customer_id=?, account_number=? WHERE id=?",
                       ("customer_100046", "100047", call["id"]))
        self.handoff(path)
        workspace = self.request("GET", browser + "/workspace", headers=headers)
        self.assertTrue(workspace["voice_available"])
        self.assertEqual([item["id"] for item in workspace["calls"]], [call["id"]])
        detail_path = browser + path
        self.request("GET", detail_path, expected=404, headers=headers)
        self.request("GET", customer_path, expected=404, headers=headers)
        assignment = workspace["assignment"]
        joined = self.request("POST", browser + f"/assignments/{assignment['id']}/accept", headers=headers)
        self.assertEqual(joined["state"], "accepted")
        customer = self.request("GET", customer_path, headers=headers)
        self.assertEqual([item["number"] for item in customer["accounts"]], ["100047"])
        self.request("GET", browser + "/customers/customer_100042", expected=404, headers=headers)
        self.request("GET", "/api/v1/customers/customer_100046", expected=403, headers=headers)

        data = {"event_id": "browser-note", "text": "Проверить оборудование"}
        note = self.request("POST", detail_path + "/notes", payload=data, headers=headers, expected=201)
        repeated = self.request("POST", detail_path + "/notes", payload=data, headers=headers, expected=201)
        self.assertEqual(repeated, note)
        detail = self.request("GET", detail_path, headers=headers)
        self.assertEqual(detail["notes"], [note])
        self.assertNotIn("call.operator_note", [event["type"] for event in detail["events"]])
        self.assertEqual(self.request("GET", browser + "/analytics", headers=headers)["accepted_calls"], 1)
        self.request("PATCH", browser + "/status", payload={"status": "paused"}, expected=409, headers=headers)
        with self.open_request(browser + "/events", headers=headers) as stream:
            self.assertEqual(stream.readline().strip(), b"retry: 2000")
            self.assertEqual(stream.readline().strip(), b"")
            self.request("POST", "/api/v1/auth/logout", expected=204, headers=headers)
            self.assertEqual(stream.readline(), b"")
        self.request("GET", detail_path, expected=401, headers=headers)

    def test_manager_snapshot_reads_live_queue_and_assignments(self):
        snapshot_path = "/api/v1/manager/contact-center"
        self.request("GET", snapshot_path, expected=401)
        self.request("GET", snapshot_path, expected=403, headers=self.browser_session("operator"))
        manager = self.browser_session("manager")
        self.assertEqual(self.request("GET", snapshot_path, headers=manager)["total"], 0)

        assigned, assigned_path = self.start_call("provider/manager-offer")
        waiting, waiting_path = self.start_call("provider/manager-waiting")
        self.handoff(assigned_path)
        self.handoff(waiting_path, priority="high")
        data = self.request("GET", snapshot_path + "?limit=1", headers=manager)
        self.assertEqual(data["total"], 2)
        self.assertIn({"code": DEPARTMENT, "name": "Техническая поддержка"}, data["departments"])
        self.assertEqual([row["call_id"] for row in data["items"]], [waiting["id"]])
        self.assertIsNone(data["items"][0]["assignment"])

        offered_url = snapshot_path + f"?department={DEPARTMENT}&state=offered"
        offered, = self.request("GET", offered_url, headers=manager)["items"]
        self.assertEqual(offered["call_id"], assigned["id"])
        self.assertEqual(offered["assignment"]["employee_id"], "operator_1")
        self.assertEqual(offered["assignment"]["state"], "offered")
        self.assertNotIn("customer_id", offered)
        self.assertEqual(self.request("GET", offered_url + "&offset=1", headers=manager)["items"], [])
        self.request("GET", snapshot_path + "?state=closed", expected=422, headers=manager)

        self.accept(offered["assignment"])
        connecting, = self.request("GET", snapshot_path + "?state=connecting", headers=manager)["items"]
        self.assertEqual(connecting["assignment"]["state"], "accepted")
        employee_path = "/api/v1/employees/operator_1"
        self.request("PATCH", employee_path, payload={"status": "paused"}, expected=409, headers=manager)
        self.voice("POST", assigned_path + f"/assignments/{connecting['assignment']['id']}/connected")
        self.finish(assigned_path)
        team = self.request("GET", "/api/v1/employees", headers=manager)
        self.assertEqual(next(item for item in team if item["id"] == "operator_1")["status"], "available")
        self.assertEqual(self.request("GET", snapshot_path, headers=manager)["total"], 1)

    def test_manager_analytics_uses_period_department_and_assignment(self):
        route = "/api/v1/manager/analytics?from_date=2030-01-01&to_date=2030-01-02"
        self.request("GET", route, expected=401)
        self.request("GET", route, expected=403, headers=self.browser_session("operator"))
        manager = self.browser_session("manager")
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("INSERT INTO cc_departments (code,name,enabled) VALUES ('test_l2','Линия 2',1)")
            db.executemany("""
                INSERT INTO calls (id,department,status,outcome,started_at,connected_at,ended_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, [
                ("report-handled", "test_l2", "completed", "answered", "2030-01-01 20:59:00", "2030-01-01 20:59:10", "2030-01-01 21:00:10"),
                ("report-abandoned", "test_l2", "abandoned", "unresolved", "2030-01-01 21:03:00", None, "2030-01-01 21:03:15"),
            ])
            db.execute("""
                INSERT INTO cc_live_queue (call_id,department,priority,required_skills,state,queued_at)
                VALUES ('report-handled','test_l2','normal','[]','closed','2030-01-01 20:59:12')
            """)
            db.execute("""
                INSERT INTO cc_assignments (id,call_id,employee_id,state,offered_at,accepted_at,connected_at,ended_at)
                VALUES ('report-assignment','report-handled','operator_1','ended',
                        '2030-01-01 20:59:14','2030-01-01 20:59:20','2030-01-01 20:59:30','2030-01-01 21:00:10')
            """)
            db.execute("""
                INSERT INTO tickets (id,call_id,department,status,priority,title,summary,created_at,queued_at,started_at,
                                     closed_at,assigned_employee_id)
                VALUES ('T-report','report-handled','test_l2','closed','normal','Проверка','Проверка',
                        '2030-01-01 20:59:30','2030-01-01 20:59:30','2030-01-01 21:00:00','2030-01-01 21:01:00','operator_2')
            """)

        report = self.request("GET", route + "&department=test_l2", headers=manager)
        self.assertEqual([report[key] for key in (
            "total_calls", "accepted_calls", "abandoned_calls", "total_tickets", "resolved_tickets",
            "average_answer_seconds", "average_duration_seconds", "average_wait_seconds",
        )], [2, 1, 1, 1, 1, 10, 60, 30])
        self.assertEqual([(item["total_calls"], item["total_tickets"], item["resolved_tickets"])
                          for item in report["daily"]], [(1, 1, 0), (1, 0, 1)])
        self.assertEqual(report["by_department"][0]["name"], "Линия 2")
        self.assertEqual(report["outcomes"], [{"outcome": "answered", "count": 1}, {"outcome": "unresolved", "count": 1}])

        employee_report = self.request("GET", route + "&employee_id=operator_1", headers=manager)
        self.assertEqual(employee_report["total_calls"], 1)
        self.assertEqual(employee_report["average_answer_seconds"], 20)
        self.assertEqual(employee_report["average_duration_seconds"], 40)
        self.assertEqual(employee_report["resolved_tickets"], 0)
        self.assertEqual(self.request("GET", route + "&employee_id=operator_2", headers=manager)["resolved_tickets"], 1)
        self.request("GET", "/api/v1/manager/analytics?from_date=2030-01-02&to_date=2030-01-01", expected=422, headers=manager)

    def test_abandoned_call_case_is_claimable_and_settings_are_personal(self):
        self.move_second_operator()
        _, path = self.start_call("provider/case-queue")
        message = self.voice("POST", path + "/messages", payload={
            "event_id": "consent", "speaker": "customer", "text": "Да, создайте обращение.",
        })
        ticket_id = "T-CC-DROPPED"
        recorded = self.voice("POST", path + "/ticket", payload={
            "confirmation_message_id": message["id"], "department": DEPARTMENT,
            "handoff": {
                "ticket_id": ticket_id, "customer_request": "Нет интернета", "summary": "Нужна диагностика.",
                "customer_report": "Роутер не видит сеть.", "verified_facts": [],
                "assumptions": ["Возможна проблема с оборудованием"], "actions_taken": ["Уточнили признаки"],
                "open_question": "Горит ли индикатор?", "secondary_questions": [], "confirmed_at": message["created_at"],
            },
        })
        case_path = "/cases/" + ticket_id
        self.assertEqual(recorded["status"], "queued")
        self.operator("POST", case_path + "/claim", expected=404)
        self.finish(path, "abandoned")
        entry, = [case for case in self.operator("GET", "/cases/queue") if case["id"] == ticket_id]
        self.assertEqual(set(entry), {"id", "department", "priority", "queued_at"})
        self.operator("POST", case_path + "/claim", token=CONNECTION_OPERATOR, expected=404)

        def claim(token):
            try:
                with self.open_request(CONTACT_CENTER + case_path + "/claim", method="POST", token=token) as response:
                    return response.code, token
            except HTTPError as error:
                with error:
                    return error.code, token

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = sorted(executor.map(claim, (OPERATOR, OTHER_OPERATOR)))
        self.assertEqual([code for code, _ in results], [200, 404])
        claimed = self.operator("POST", case_path + "/claim", token=results[0][1])
        self.assertEqual(claimed["status"], "in_progress")
        context = self.operator("GET", case_path + "/context", token=results[0][1])
        self.assertEqual(context["call_outcome"], "ticket_created")
        self.assertEqual(context["handoff"]["assumptions"], ["Возможна проблема с оборудованием"])
        self.assertEqual(context["handoff"]["actions_taken"], ["Уточнили признаки"])
        self.operator("GET", case_path + "/context", token=results[1][1], expected=404)
        self.operator("GET", path, token=results[0][1], expected=404)

        self.assertTrue(self.operator("GET", "/profile/settings")["notifications_enabled"])
        settings = {"notifications_enabled": False, "sound_enabled": False}
        self.assertEqual(self.operator("PUT", "/profile/settings", payload=settings), settings)
        self.assertTrue(self.operator("GET", "/profile/settings", token=OTHER_OPERATOR)["sound_enabled"])
        self.stop_api()
        self.start_api()
        self.assertEqual(self.operator("GET", "/profile/settings"), settings)

    def test_concurrent_calls_and_accepts_reserve_one_operator(self):
        first_call, first_path = self.start_call("provider/concurrent-a")
        second_call, second_path = self.start_call("provider/concurrent-b")
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(self.handoff, (first_path, second_path)))
        assignments = [self.voice("GET", path + "/assignment") for path in (first_path, second_path)]
        offered, = [assignment for assignment in assignments if assignment is not None]
        self.assertEqual(offered["employee_id"], "operator_1")
        waiting_call_id, = {first_call["id"], second_call["id"]} - {offered["call_id"]}
        queue = self.operator("GET", "/queue")
        self.assertEqual([(row["call_id"], row["state"]) for row in queue], [(waiting_call_id, "waiting")])

        with ThreadPoolExecutor(max_workers=2) as executor:
            accepted = list(executor.map(self.accept, (offered, offered)))
        self.assertEqual([item["state"] for item in accepted], ["accepted", "accepted"])
        self.assertEqual(accepted[0], accepted[1])
        commands = self.voice("GET", f"/calls/{offered['call_id']}/commands")
        self.assertEqual([command["kind"] for command in commands], ["connect"])

    def test_paused_operator_and_abandoned_queue_entry(self):
        self.operator("PATCH", "/profile/status", payload={"status": "paused"})
        call, path = self.start_call("provider/disconnected")
        self.assertEqual(self.handoff(path)["state"], "waiting")
        self.assertIsNone(self.voice("GET", path + "/assignment"))
        queue = self.operator("GET", "/queue")
        self.assertEqual([(item["call_id"], item["position"]) for item in queue], [(call["id"], 1)])
        self.finish(path, "abandoned")
        self.operator("PATCH", "/profile/status", payload={"status": "available"})
        self.assertEqual(self.operator("GET", "/queue"), [])
        self.assertIsNone(self.voice("GET", path + "/assignment"))

    def test_offer_expires_and_late_accept_cannot_claim_reassignment(self):
        self.stop_api()
        self.env["IRIS_ASSIGNMENT_TIMEOUT_SECONDS"] = "2"
        self.start_api()
        self.move_second_operator()
        _, path = self.start_call("provider/expiry")
        self.handoff(path)
        first = self.voice("GET", path + "/assignment")
        self.assertEqual(first["employee_id"], "operator_1")

        deadline = monotonic() + 8
        while monotonic() < deadline:
            replacement = self.voice("GET", path + "/assignment")
            if replacement and replacement["id"] != first["id"]:
                break
            sleep(0.1)
        else:
            self.fail("Expired offer was not reassigned")
        self.assertEqual(replacement["employee_id"], "operator_2")
        self.accept(first, expected=409)
        self.assertEqual(self.accept(replacement, token=OTHER_OPERATOR)["state"], "accepted")

    def test_failed_voice_connection_requeues_and_rejects_late_audio(self):
        self.move_second_operator()
        _, path = self.start_call("provider/audio-failure")
        self.handoff(path)
        assigned = self.voice("GET", path + "/assignment")
        self.assertEqual(assigned["employee_id"], "operator_1")
        self.accept(assigned)
        assignment_path = f"{path}/assignments/{assigned['id']}"
        failure = self.voice("POST", assignment_path + "/failed")
        self.assertEqual(failure["state"], "failed")
        self.assertEqual(self.voice("POST", assignment_path + "/failed"), failure)
        self.assertEqual(self.operator("GET", "/profile")["status"], "available")
        replacement = self.voice("GET", path + "/assignment")
        self.assertEqual((replacement["employee_id"], replacement["state"]), ("operator_2", "offered"))
        self.voice("POST", assignment_path + "/connected", expected=409)

    def test_connection_timeout_releases_employee_and_invalidates_connect_command(self):
        self.stop_api()
        self.env["IRIS_CONNECTION_TIMEOUT_SECONDS"] = "2"
        self.start_api()
        _, path = self.start_call("provider/connection-timeout")
        self.handoff(path)
        offer = self.voice("GET", path + "/assignment")
        self.accept(offer)
        command, = self.voice("GET", path + "/commands")

        deadline = monotonic() + 8
        while monotonic() < deadline:
            if self.voice("GET", path + "/assignment") is None:
                break
            sleep(0.1)
        else:
            self.fail("Unconfirmed audio reservation did not expire")
        self.assertEqual(self.operator("GET", "/profile")["status"], "available")
        self.assertEqual([item["kind"] for item in self.voice("GET", path + "/commands")], ["cancel_connect"])
        self.voice("POST", path + f"/commands/{command['id']}/ack", expected=409)
        self.voice("POST", path + f"/assignments/{offer['id']}/connected", expected=409)

    def test_demo_operator_receives_calls_across_departments(self):
        self.stop_api()
        self.env["IRIS_DEMO_OPERATOR_ID"] = "operator_1"
        self.start_api()
        headers = self.browser_session("operator")
        path = "/api/v1/operator/workspace"
        self.request("PATCH", "/api/v1/operator/status", headers=headers, payload={"status": "available"})
        for department in ("connection", DEPARTMENT):
            with self.subTest(department=department):
                call, call_path = self.start_call(f"provider/demo-{department}")
                entry = self.handoff(call_path, department=department)
                self.assertEqual((entry["department"], entry["state"]), (department, "offered"))
                workspace = self.request("GET", path, headers=headers)
                self.assertEqual(workspace["employee"]["department"], DEPARTMENT)
                self.assertEqual(workspace["assignment"]["employee_id"], "operator_1")
                self.assertEqual(workspace["assignment"]["call_id"], call["id"])
                assignment_id = workspace["assignment"]["id"]
                accepted = self.request("POST", f"/api/v1/operator/assignments/{assignment_id}/accept", headers=headers)
                self.assertEqual(accepted["state"], "accepted")
                self.finish(call_path)

    def test_demo_offer_recovers_from_expiry_and_audio_failure(self):
        self.stop_api()
        self.env["IRIS_DEMO_OPERATOR_ID"] = "operator_1"
        self.start_api()
        call, path = self.start_call("provider/demo-microphone-retry")
        self.handoff(path)
        original = self.voice("GET", path + "/assignment")
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE cc_assignments SET expires_at = ? WHERE id = ?",
                       ("2000-01-01 00:00:00", original["id"]))
        offer = self.operator("GET", "/workspace")["assignment"]
        self.assertEqual((offer["call_id"], offer["employee_id"], offer["state"]),
                         (call["id"], "operator_1", "offered"))
        self.assertNotEqual(original["id"], offer["id"])
        self.accept(original, expected=409)
        self.accept(offer)
        self.voice("POST", path + f"/assignments/{offer['id']}/failed")
        retry = self.operator("GET", "/workspace")["assignment"]
        self.assertEqual(retry["state"], "offered")
        self.assertNotEqual(offer["id"], retry["id"])
        self.operator("POST", f"/assignments/{retry['id']}/decline")
        self.assertIsNone(self.operator("GET", "/workspace")["assignment"])
        self.assertEqual(len(self.operator("GET", "/queue")), 1)
        self.finish(path)
        self.assertEqual(self.operator("GET", "/queue"), [])

    def test_routing_uses_priority_skill_shift_and_longest_available(self):
        self.operator("PATCH", "/profile/status", payload={"status": "paused"})
        self.move_second_operator()
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE cc_workforce SET on_shift = 0 WHERE employee_id = ?", ("operator_2",))
            db.execute("INSERT INTO cc_routing_rules (category, department, required_skills) VALUES (?, ?, ?)", (
                "fiber", DEPARTMENT, json.dumps(["fiber_test"]),
            ))

        low, low_path = self.start_call("provider/priority-low")
        self.assertEqual(self.handoff(low_path, priority="low")["state"], "waiting")
        high, high_path = self.start_call("provider/priority-high")
        high_request = self.handoff(high_path, category="fiber", department=None, priority="high")
        self.assertEqual((high_request["department"], high_request["required_skills"]), (DEPARTMENT, ["fiber_test"]))
        self.assertEqual([(item["call_id"], item["position"]) for item in self.operator("GET", "/queue")], [
            (high["id"], 1), (low["id"], 2),
        ])
        self.assertIsNone(self.voice("GET", high_path + "/assignment"))
        self.assertIsNone(self.voice("GET", low_path + "/assignment"))

        self.operator("PATCH", "/profile/status", payload={"status": "available"})
        self.assertEqual(self.voice("GET", low_path + "/assignment")["employee_id"], "operator_1")
        self.assertIsNone(self.voice("GET", high_path + "/assignment"))
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE cc_workforce SET skills = ?, on_shift = 1 WHERE employee_id = ?", (
                json.dumps(["fiber_test"]), "operator_2",
            ))
        self.operator("GET", "/workspace", token=OTHER_OPERATOR)
        self.assertEqual(self.voice("GET", high_path + "/assignment")["employee_id"], "operator_2")

        self.finish(high_path, "abandoned")
        self.finish(low_path, "abandoned")
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE cc_workforce SET available_since = ? WHERE employee_id = ?", (
                "2026-11-26 10:00:00", "operator_2",
            ))
        _, third_path = self.start_call("provider/longest-available")
        self.handoff(third_path)
        self.assertEqual(self.voice("GET", third_path + "/assignment")["employee_id"], "operator_2")

    def test_voice_specializations_wait_and_route_across_departments(self):
        self.stop_api()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM cc_departments WHERE code LIKE 'specialization_%'")
        self.start_api()

        manager = self.browser_session("manager")
        path = "/api/v1/employees/operator_1/specializations"
        payload = {"specializations": ["SALES", "L1"]}
        self.request("PUT", path, payload=payload, expected=401)
        self.request("PUT", path, payload=payload, headers=self.browser_session("operator"), expected=403)
        self.request("PUT", path, payload={"specializations": ["invalid"]}, headers=manager, expected=422)
        self.request("PUT", path, payload=payload, headers=manager)

        _, sales_path = self.start_call("provider/sales")
        sales = self.handoff(sales_path, category="SALES", department="connection")
        self.assertEqual((sales["department"], sales["state"]), ("specialization_sales", "offered"))
        sales_offer = self.voice("GET", sales_path + "/assignment")
        repeated = self.handoff(sales_path, category="SALES", department="connection")
        self.assertEqual((repeated["department"], repeated["state"]), (sales["department"], sales["state"]))
        self.assertEqual(self.voice("GET", sales_path + "/assignment"), sales_offer)
        self.assertEqual(sales_offer["employee_id"], "operator_1")
        self.accept(sales_offer)
        self.voice("POST", sales_path + f"/assignments/{sales_offer['id']}/connected")

        l1_call, l1_path = self.start_call("provider/l1")
        _, l2_path = self.start_call("provider/l2")
        for call_path, code, department in (
            (l1_path, "L1", "specialization_l1"), (l2_path, "L2", "specialization_l2"),
        ):
            handoff = self.handoff(call_path, category=code, department=None)
            self.assertEqual((handoff["department"], handoff["state"], handoff["position"]), (department, "waiting", 1))
            self.assertIsNone(self.voice("GET", call_path + "/assignment"))
        self.assertEqual([entry["call_id"] for entry in self.operator("GET", "/queue")], [l1_call["id"]])
        self.assertEqual(self.operator("GET", "/queue", token=CONNECTION_OPERATOR), [])

        self.finish(sales_path)
        self.operator("POST", "/profile/complete-wrap-up")
        l1_offer = self.voice("GET", l1_path + "/assignment")
        self.assertEqual(l1_offer["employee_id"], "operator_1")
        self.request("PUT", path, payload={"specializations": ["SALES"]}, headers=manager)
        self.assertIsNone(self.voice("GET", l1_path + "/assignment"))
        self.accept(l1_offer, expected=409)

        employee_path = "/api/v1/employees/operator_3/specializations"
        self.operator("PUT", "/profile/settings", token=CONNECTION_OPERATOR, payload={"sound_enabled": False})
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE cc_workforce SET skills = ? WHERE employee_id = 'operator_3'", (json.dumps(["fiber"]),))
        saved = self.request("PUT", employee_path, payload={"specializations": ["L2", "L2"]}, headers=manager)
        self.assertEqual((saved["department"], saved["specializations"]), ("connection", ["L2"]))
        profile = self.operator("GET", "/profile", token=CONNECTION_OPERATOR)
        self.assertEqual(profile["skills"], ["fiber", "L2"])
        settings = self.operator("GET", "/profile/settings", token=CONNECTION_OPERATOR)
        self.assertFalse(settings["sound_enabled"])
        l2_offer = self.voice("GET", l2_path + "/assignment")
        self.assertEqual(l2_offer["employee_id"], "operator_3")
        self.assertEqual(self.accept(l2_offer, token=CONNECTION_OPERATOR)["state"], "accepted")
        self.request("PUT", employee_path, payload={"specializations": []}, headers=manager)
        self.assertEqual(self.voice("GET", l2_path + "/assignment")["state"], "accepted")

    def test_transfer_to_department_and_employee_waits_for_voice_ack(self):
        call, path = self.start_call("provider/transfer")
        self.handoff(path)
        original = self.voice("GET", path + "/assignment")
        self.accept(original)
        self.voice("POST", path + f"/assignments/{original['id']}/connected")
        command_path = f"/assignments/{original['id']}/control"
        transfer = {"event_id": "transfer-1", "action": "transfer", "department": "connection"}
        self.operator("POST", command_path, token=CONNECTION_OPERATOR, payload=transfer, expected=404)
        command = self.operator("POST", command_path, payload=transfer)
        self.assertEqual(command["kind"], "transfer")
        self.assertEqual(self.operator("POST", command_path, payload=transfer), command)
        self.assertEqual(self.voice("GET", path + "/assignment")["id"], original["id"])
        self.assertIsNone(self.operator("GET", "/workspace", token=CONNECTION_OPERATOR)["assignment"])

        ack_path = path + f"/commands/{command['id']}/ack"
        ack = self.voice("POST", ack_path)
        self.assertEqual(self.voice("POST", ack_path), ack)
        replacement = self.voice("GET", path + "/assignment")
        self.assertEqual((replacement["employee_id"], replacement["state"]), ("operator_3", "offered"))
        self.assertEqual(self.operator("GET", "/profile")["status"], "available")
        self.accept(replacement, token=CONNECTION_OPERATOR)
        self.assertEqual(self.operator("GET", path, token=CONNECTION_OPERATOR)["phase"], "operator_joining")
        connected = self.voice("POST", path + f"/assignments/{replacement['id']}/connected")
        self.assertEqual((connected["call_id"], connected["state"]), (call["id"], "connected"))

        self.move_second_operator()
        second_control = f"/assignments/{replacement['id']}/control"
        to_employee = {"event_id": "transfer-2", "action": "transfer", "target_employee_id": "operator_2"}
        targeted = self.operator("POST", second_control, token=CONNECTION_OPERATOR, payload=to_employee)
        self.assertEqual(targeted["payload"]["target_employee_id"], "operator_2")
        self.assertEqual(self.voice("GET", path + "/assignment")["id"], replacement["id"])
        self.voice("POST", path + f"/commands/{targeted['id']}/ack")
        employee_offer = self.voice("GET", path + "/assignment")
        self.assertEqual((employee_offer["employee_id"], employee_offer["state"]), ("operator_2", "offered"))
        self.assertEqual(self.accept(employee_offer, token=OTHER_OPERATOR)["state"], "accepted")

    def test_reconciliation_finishes_only_reported_missing_asterisk_calls_after_restart(self):
        stale, stale_path = self.start_call("asterisk:missing-after-restart")
        self.handoff(stale_path)
        assignment = self.voice("GET", stale_path + "/assignment")
        self.accept(assignment)
        self.voice("POST", stale_path + f"/assignments/{assignment['id']}/connected")
        end_command = self.operator("POST", f"/assignments/{assignment['id']}/control", payload={
            "event_id": "stale-end", "action": "end",
        })
        self.assertEqual(self.voice("GET", stale_path + "/commands"), [end_command])
        message = self.voice("POST", stale_path + "/messages", payload={
            "event_id": "stale-ticket-consent", "speaker": "customer", "text": "Да, передайте оператору.",
        })
        handoff = {
            "ticket_id": "T-STALE", "customer_request": "Проверить связь", "summary": "Перебои со связью",
            "customer_report": "Интернет пропадает", "verified_facts": [], "open_question": "Проверить линию",
            "secondary_questions": [], "confirmed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.voice("POST", stale_path + "/ticket", payload={
            "handoff": handoff, "confirmation_message_id": message["id"], "department": DEPARTMENT,
        })
        live, live_path = self.start_call("asterisk:still-live")
        self.handoff(live_path)
        ringing = self.voice("POST", "/calls", payload={"provider_call_id": "asterisk:missing-ringing"})
        unmanaged, unmanaged_path = self.start_call("fixture/non-asterisk")
        self.stop_api()
        self.start_api()

        list_path, post_path = "/live-asterisk-calls", "/reconcile-calls"
        self.voice("GET", list_path, token=None, expected=401)
        self.voice("POST", post_path, token=OPERATOR, payload={"call_ids": [stale["id"]]}, expected=401)
        self.assertEqual(set(self.voice("GET", list_path)["call_ids"]), {stale["id"], live["id"], ringing["id"]})
        missing = {"call_ids": [stale["id"], unmanaged["id"], ringing["id"], stale["id"]]}
        ended = self.voice("POST", post_path, payload=missing)
        self.assertEqual(set(ended["finished_call_ids"]), {stale["id"], ringing["id"]})
        self.assertEqual(self.voice("POST", post_path, payload=missing), {"finished_call_ids": []})
        self.assertEqual(self.voice("GET", list_path), {"call_ids": [live["id"]]})
        self.assertIsNone(self.voice("GET", stale_path + "/assignment"))
        self.assertEqual(self.voice("GET", stale_path + "/commands"), [])
        ended_call = self.operator("GET", stale_path)
        self.assertEqual((ended_call["status"], ended_call["outcome"]), ("failed", "ticket_created"))
        self.assertIn(message, ended_call["transcript"])
        self.assertEqual(self.voice("POST", "/calls/" + ringing["id"] + "/connected")["status"], "abandoned")
        self.assertEqual(self.voice("POST", unmanaged_path + "/connected")["status"], "active")
        next_offer = self.voice("GET", live_path + "/assignment")
        self.assertEqual((next_offer["employee_id"], next_offer["state"]), ("operator_1", "offered"))
        self.assertEqual(self.operator("GET", "/profile")["status"], "available")

    def test_startup_releases_legacy_wrap_up_without_changing_paused_presence(self):
        self.stop_api()
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute("UPDATE employees SET status = 'wrap_up' WHERE id = 'operator_1'")
            db.execute("UPDATE employees SET status = 'paused' WHERE id = 'operator_2'")
            db.execute("""INSERT INTO cc_workforce (
                employee_id, role, skills, on_shift, notifications_enabled, sound_enabled, available_since
            ) VALUES ('operator_1', 'operator', '[]', 0, 1, 1, '2026-11-27 10:00:00')
            ON CONFLICT(employee_id) DO UPDATE SET on_shift = 0""")
        self.start_api()
        previous_wrap_up = self.operator("GET", "/profile")
        self.assertEqual(previous_wrap_up["status"], "available")
        self.assertFalse(previous_wrap_up["on_shift"])
        self.assertFalse(previous_wrap_up["available_for_assignment"])
        self.assertEqual(self.operator("GET", "/profile", token=OTHER_OPERATOR)["status"], "paused")
        self.assertEqual(self.operator("POST", "/profile/complete-wrap-up")["status"], "available")

    def test_restart_preserves_assignment_transcript_commands_and_sse_cursor(self):
        call, path = self.start_call("provider/restart")
        self.handoff(path)
        assignment = self.voice("GET", path + "/assignment")
        accepted = self.accept(assignment)
        commands = self.voice("GET", path + "/commands")
        with closing(sqlite3.connect(self.database, timeout=5)) as db:
            cursor = db.execute("SELECT max(id) FROM operation_events").fetchone()[0]
        transcript = self.voice("POST", path + "/messages", payload={
            "event_id": "restart-transcript", "speaker": "operator", "text": "Проверяю состояние линии.",
        })
        self.stop_api()
        self.start_api()
        self.assertEqual(self.voice("GET", path + "/assignment"), accepted)
        self.assertEqual(self.voice("GET", path + "/commands"), commands)
        self.assertIn(transcript, self.operator("GET", path)["transcript"])
        with self.open_request(CONTACT_CENTER + "/events", token=OPERATOR,
                               headers={"Last-Event-ID": str(cursor)}) as stream:
            self.assertEqual(stream.headers.get_content_type(), "text/event-stream")
            self.assertTrue(stream.readline().startswith(b"retry:"))
            self.assertEqual(stream.readline(), b"\n")
            event_id = int(stream.readline().decode("utf-8").removeprefix("id: "))
            self.assertGreater(event_id, cursor)
            self.assertEqual(stream.readline(), b"event: change\n")
            event = json.loads(stream.readline().decode("utf-8").removeprefix("data: "))
            self.assertEqual((event["type"], event["call_id"]), ("call.transcript", call["id"]))
