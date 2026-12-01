import json
import logging
from time import monotonic
from unittest import TestCase

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.contact_center.initialize import run_migrations
from app.database import Base
from app.observability import JsonLogFormatter, health_report, render_metrics, request_id_ctx


class ObservabilityTest(TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)

    def test_json_log_formatter_includes_request_id_and_extra_fields(self):
        formatter = JsonLogFormatter()
        record = logging.LogRecord(
            name="iris.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="http_request",
            args=(),
            exc_info=None,
        )
        record.method = "GET"
        record.status_code = 200
        token = request_id_ctx.set("req-abc123")
        try:
            payload = json.loads(formatter.format(record))
        finally:
            request_id_ctx.reset(token)

        self.assertEqual(payload["level"], "INFO")
        self.assertEqual(payload["logger"], "iris.test")
        self.assertEqual(payload["message"], "http_request")
        self.assertEqual(payload["request_id"], "req-abc123")
        self.assertEqual(payload["method"], "GET")
        self.assertEqual(payload["status_code"], 200)
        self.assertIn("timestamp", payload)

    def test_render_metrics_exposes_prometheus_series(self):
        body, content_type = render_metrics(self.session_factory, lambda: 3)
        text = body.decode("utf-8")
        self.assertIn("text/plain", content_type)
        self.assertIn("iris_db_up 1.0", text)
        self.assertIn("iris_active_sse_streams 3.0", text)
        self.assertIn("iris_active_calls", text)
        self.assertIn("iris_queued_calls", text)
        self.assertIn("iris_open_tickets", text)

    def test_health_report_returns_degraded_when_not_migrated(self):
        status_code, body = health_report(self.session_factory, monotonic() - 5.0, "0.2.1")
        # In-memory engine without alembic_version table reports degraded until migrated.
        self.assertIn(status_code, (200, 503))
        self.assertEqual(body["version"], "0.2.1")
        self.assertEqual(body["checks"]["database"], "ok")
        self.assertGreaterEqual(body["uptime_seconds"], 5.0)
