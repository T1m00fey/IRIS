import os
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.api.audit import get_audit_logs
from app.api.customers import customer as get_customer_card
from app.api.operations import get_call
from app.auth import CurrentUser, require_auditor_or_manager, require_manager
from app.auth.credentials import seed_auth
from app.core.crm_seed import seed_crm
from app.core.operations_seed import seed_operations
from app.database import Base


def fake_request(path: str = "/") -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "client": ("10.0.0.5", 12345),
    })


class AuditLogTest(TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        with patch.dict(os.environ, {"IRIS_DEMO": "1"}):
            seed_crm(self.db)
            seed_operations(self.db)
            seed_auth(self.db)
            self.db.commit()

        self.manager = CurrentUser(id="user_manager", username="manager", full_name="Manager", role="manager", employee_id=None, company="SkyNet")
        self.auditor = CurrentUser(id="user_auditor", username="auditor", full_name="Auditor", role="auditor", employee_id=None, company="SkyNet")
        self.operator = CurrentUser(id="user_operator", username="operator", full_name="Operator", role="operator", employee_id="operator_1", company="SkyNet")

    def test_customer_and_transcript_views_are_audited(self):
        from sqlalchemy import select
        from app.core.crm_models import Customer

        customer_id = self.db.scalar(select(Customer.id).limit(1))
        self.assertIsNotNone(customer_id)
        detail = get_customer_card(customer_id, self.db, fake_request(f"/api/v1/customers/{customer_id}"), self.manager)
        self.assertEqual(detail.id, customer_id)

        call_detail = get_call("call_1042", self.db, fake_request("/api/v1/calls/call_1042"), self.manager)
        self.assertEqual(call_detail.id, "call_1042")

        logs = get_audit_logs(self.db, actor_username="manager", limit=20, offset=0)
        actions = [(entry.action, entry.resource_type, entry.resource_id, entry.ip_address) for entry in logs.items]
        self.assertIn(("customer.view", "customer", customer_id, "10.0.0.5"), actions)
        self.assertIn(("call.transcript.view", "call", "call_1042", "10.0.0.5"), actions)

    def test_auditor_role_can_read_audit_logs_but_not_manager_routes(self):
        self.assertEqual(require_auditor_or_manager(self.auditor).role, "auditor")
        self.assertEqual(require_auditor_or_manager(self.manager).role, "manager")
        with self.assertRaises(HTTPException) as op_err:
            require_auditor_or_manager(self.operator)
        self.assertEqual(op_err.exception.status_code, 403)
        with self.assertRaises(HTTPException) as mgr_err:
            require_manager(self.auditor)
        self.assertEqual(mgr_err.exception.status_code, 403)
