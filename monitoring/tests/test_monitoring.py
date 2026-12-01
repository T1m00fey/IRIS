import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from uuid import uuid4

from fastapi import FastAPI
from prometheus_client import CollectorRegistry, generate_latest

from monitoring.events import CallCorrelation, Component, Dependency, Result, SafeJsonFormatter, request_id
from monitoring.http import HttpMetrics
from monitoring.integrations import IntegrationMetrics
from monitoring.sqlite_exporter import ContactCenterCollector


class PrivacyTest(TestCase):
    def test_runtime_message_args_exception_and_extras_are_discarded(self):
        secret = "PIN 123456 +70000000001 Bearer test-secret"
        record = logging.LogRecord("dynamic." + secret, logging.ERROR, secret, 1, "%s", (secret,),
                                   (ValueError, ValueError(secret), None), stack_info=secret)
        record.iris_call_ref = secret
        record.iris_event = secret
        fields = json.loads(SafeJsonFormatter(Component.CORE).format(record))
        self.assertEqual(set(fields), {"ts", "level", "component", "event"})
        self.assertEqual(fields["event"], "runtime")

    def test_call_reference_is_keyed_and_rejects_other_id_formats(self):
        key = b"a" * 32
        call_id = "call_" + "0" * 64
        reference = CallCorrelation(key).reference(call_id)
        self.assertEqual(reference, CallCorrelation(key).reference(call_id))
        self.assertNotEqual(reference, CallCorrelation(b"b" * 32).reference(call_id))
        self.assertIsNone(CallCorrelation(key).reference("+70000000001"))


class HttpMetricsTest(IsolatedAsyncioTestCase):
    async def test_fastapi_route_template_and_server_generated_correlation(self):
        app = FastAPI()

        @app.get("/calls/{call_id}")
        async def lookup(call_id):
            return {"ok": True}

        secret = "Bearer test-secret"
        call_id = "call_" + "0" * 64
        correlation = CallCorrelation(b"a" * 32)
        registry = CollectorRegistry()
        middleware = HttpMetrics(app, registry, correlation)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            pass

        incoming_id = uuid4()
        with self.assertLogs("iris.telemetry", level="INFO") as logs:
            for path in ("/calls/" + call_id, "/unknown/" + secret):
                await middleware({"type": "http", "method": "GET", "path": path,
                                  "query_string": secret.encode(),
                                  "headers": [(b"authorization", secret.encode()),
                                              (b"x-request-id", incoming_id.hex.encode())]}, receive, send)

        formatter = SafeJsonFormatter(Component.CORE)
        fields = [json.loads(formatter.format(record)) for record in logs.records]
        self.assertEqual(fields[0]["call_ref"], correlation.reference(call_id).hex)
        self.assertNotEqual(fields[0]["request_id"], fields[1]["request_id"])
        self.assertTrue(all(entry["request_id"] != incoming_id.hex for entry in fields))
        self.assertIsNone(request_id.get())
        metrics = generate_latest(registry).decode()
        self.assertIn('route="/calls/{call_id}"', metrics)
        self.assertIn('route="unmatched"', metrics)
        self.assertNotIn(call_id, metrics + str(fields))
        self.assertNotIn(secret, metrics + str(fields))

    async def test_failure_before_and_after_headers(self):
        async def send(message):
            pass

        for response_started in (False, True):
            async def fail(scope, receive, respond):
                if response_started:
                    await respond({"type": "http.response.start", "status": 200})
                raise RuntimeError("test-secret")

            registry = CollectorRegistry()
            metrics = HttpMetrics(fail, registry)
            with self.assertLogs("iris.telemetry", level="INFO"), self.assertRaises(RuntimeError):
                await metrics({"type": "http", "method": "GET"}, None, send)
            status = "2xx" if response_started else "5xx"
            self.assertEqual(registry.get_sample_value("iris_http_requests_total", {
                "method": "GET", "route": "unmatched", "status_class": status,
            }), 1)
            self.assertEqual(registry.get_sample_value("iris_http_response_errors_total", {
                "method": "GET", "route": "unmatched",
            }), int(response_started))


class SnapshotTest(TestCase):
    def test_snapshot_uses_wal_and_exports_only_bounded_aggregates(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "core.sqlite3"
            secret = "+70000000001"
            with closing(sqlite3.connect(path)) as db:
                db.executescript(f"""
                    PRAGMA journal_mode = WAL;
                    CREATE TABLE calls (status);
                    CREATE TABLE cc_live_queue (department, state, queued_at);
                    CREATE TABLE cc_assignments (state);
                    CREATE TABLE employees (id, status);
                    CREATE TABLE cc_workforce (employee_id, role, on_shift);
                    INSERT INTO calls VALUES ('ringing'), ('active'), ('completed');
                    INSERT INTO cc_live_queue VALUES
                      ('technical_support', 'waiting', datetime('now', '-5 minutes')),
                      ('technical_support', 'closed', datetime('now', '-1 hour')),
                      ('{secret}', 'connecting', datetime('now', '-1 minute')),
                      ('test-secret', 'connecting', datetime('now', '-2 minutes'));
                    INSERT INTO cc_assignments VALUES ('accepted'), ('connected'), ('ended');
                    INSERT INTO employees VALUES ('employee-secret', 'available'), ('offline-secret', 'offline');
                    INSERT INTO cc_workforce VALUES ('employee-secret', 'operator', 1), ('offline-secret', 'operator', 0);
                """)
                registry = CollectorRegistry()
                registry.register(ContactCenterCollector(path))
                self.assertTrue(path.with_name(path.name + "-wal").is_file())
                metrics = generate_latest(registry).decode()
                self.assertEqual(registry.get_sample_value("iris_cc_snapshot_up"), 1)
                self.assertEqual(registry.get_sample_value("iris_calls", {"status": "active"}), 1)
                self.assertEqual(registry.get_sample_value("iris_cc_queue_calls", {
                    "department": "other", "state": "connecting",
                }), 2)
                self.assertGreaterEqual(registry.get_sample_value("iris_cc_queue_oldest_wait_seconds", {
                    "department": "technical_support",
                }), 299)
                self.assertEqual(registry.get_sample_value("iris_cc_assignments", {"state": "connected"}), 1)
                self.assertEqual(registry.get_sample_value("iris_cc_operators_on_shift", {"status": "available"}), 1)
                self.assertEqual(registry.get_sample_value("iris_cc_operators_on_shift", {"status": "offline"}), 0)
                self.assertNotIn(secret, metrics)
                self.assertNotIn("secret", metrics)
                with self.assertRaises(sqlite3.OperationalError), closing(sqlite3.connect(
                    ContactCenterCollector(path).uri, uri=True,
                )) as readonly:
                    readonly.execute("DELETE FROM calls")

    def test_unavailable_database_omits_data_and_does_not_create_a_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "missing.sqlite3"
            with self.assertLogs("iris.telemetry", level="WARNING"):
                metrics = list(ContactCenterCollector(path).collect())
            self.assertEqual(len(metrics), 1)
            self.assertEqual(metrics[0].samples[0].value, 0)
            self.assertFalse(path.exists())

    def test_integration_operation_does_not_claim_readiness(self):
        registry = CollectorRegistry()
        metrics = IntegrationMetrics(registry)
        metrics.observe(Dependency.YANDEX_REALTIME, Result.TIMEOUT, 0.4)
        labels = {"integration": "yandex_realtime"}
        self.assertIsNone(registry.get_sample_value("iris_integration_up", labels))
        self.assertEqual(registry.get_sample_value("iris_integration_operations_total", {
            **labels, "result": "timeout",
        }), 1)
        metrics.check(Dependency.YANDEX_REALTIME, False)
        self.assertEqual(registry.get_sample_value("iris_integration_up", labels), 0)
        self.assertGreater(registry.get_sample_value("iris_integration_checked_timestamp_seconds", labels), 0)
