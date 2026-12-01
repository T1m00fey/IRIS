from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import URL, create_engine, event, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.customers import CustomerNoteInput, create_note, list_notes
from app.auth import CurrentUser
from app.auth.models import UserRecord
from app.core.contact_center import initialize as schema
from app.core.crm import get_customer, list_customers
from app.core.crm_models import Customer, CustomerNoteRecord, Incident, Payment
from app.core.crm_seed import seed_crm
from app.core.operations_models import CallRecord, TicketRecord
from app.database import Base, configure_connection


class CrmTest(TestCase):
    def setUp(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(engine.dispose)
        event.listen(engine, "connect", configure_connection)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        seed_crm(self.db)

    def test_sorts_preserve_nulls_ties_and_page_totals(self):
        self.db.add(Customer(id="no_accounts", full_name="Анна Петрова", phone="+7", status="inactive"))
        self.db.flush()
        contact = datetime(2026, 11, 27, 12)
        self.db.add_all([
            CallRecord(id="older", customer_id="customer_100042", started_at=datetime(2026, 11, 26),
                       status="completed", outcome="answered"),
            CallRecord(id="newer", customer_id="customer_100043", started_at=contact,
                       status="completed", outcome="answered"),
            TicketRecord(id="new_ticket", customer_id="customer_100042", department="billing",
                         status="queued", priority="normal", title="Test", summary="Test",
                         created_at=contact, queued_at=contact),
        ])
        for descending in (False, True):
            for sort, key in (
                ("name", lambda row: row.full_name.casefold().replace("ё", "е")),
                ("balance", lambda row: row.primary_account.balance_kopecks if row.primary_account else None),
                ("last_contact_at", lambda row: row.last_contact_at),
                ("account_count", lambda row: row.account_count),
                ("address", lambda row: row.primary_account.address.casefold().split(", кв. ")[0]
                 if row.primary_account else None),
                ("tariff", lambda row: row.primary_account.tariff_name.casefold() if row.primary_account else None),
                ("phone", lambda row: "".join(c for c in row.phone if c.isdecimal())),
                ("status", lambda row: row.status),
                ("account_number", lambda row: row.primary_account.number if row.primary_account else None),
            ):
                with self.subTest(sort=sort, descending=descending):
                    result = list_customers(self.db, None, None, sort, descending, 20, 0)
                    by_id = sorted(result.items, key=lambda row: row.id)
                    present = sorted((row for row in by_id if key(row) is not None), key=key, reverse=descending)
                    expected = present + [row for row in by_id if key(row) is None]
                    self.assertEqual(result.items, expected)
                    self.assertEqual(result.total, 13)
                    self.assertEqual(list_customers(self.db, None, None, sort, descending, 3, 1).items, expected[1:4])
        detail = get_customer(self.db, "customer_100042")
        self.assertEqual(detail.last_contact_at, contact.replace(tzinfo=UTC))
        result = list_customers(self.db, "Анна", None, "name", False, 2, 20)
        self.assertEqual((result.total, result.items), (2, []))

    def test_read_query_budget_and_sql_incident_filter(self):
        now = datetime(2026, 11, 27)
        self.db.execute(insert(Incident), [
            dict(id=f"resolved_{i}", address_id="address_100042", title="Old", description="Old",
                 status="resolved", started_at=now)
            for i in range(100)
        ])
        self.db.flush()
        statements = []

        def capture(_, __, statement, params, ___, ____):
            statements.append((statement, params))

        engine = self.db.get_bind()
        event.listen(engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, engine, "before_cursor_execute", capture)

        list_customers(self.db, None, None, "name", False, 1, 0)
        self.assertEqual(len(statements), 1)
        statements.clear()
        customer = get_customer(self.db, "customer_100042")
        self.assertEqual([item.id for item in customer.accounts[0].active_incidents], ["NET-102"])
        self.assertEqual(len(statements), 4)
        incident_query = next((sql, params) for sql, params in statements if "JOIN incidents" in sql)
        self.assertIn("incidents.status IN", incident_query[0])
        self.assertIn("investigating", incident_query[1])
        statements.clear()
        self.assertEqual(list_notes("customer_100042", self.db), [])
        self.assertEqual(len(statements), 1)

    def test_crm_foreign_keys_and_atomic_note_insert(self):
        author = CurrentUser(id="author", username="author", full_name="Test", role="manager",
                             employee_id=None, company=None)
        self.db.add(UserRecord(**author.model_dump(), password_hash="test", demo_only=True))
        self.db.commit()
        now = datetime(2026, 11, 27)
        for table, values in (
            (Payment, dict(id="orphan_payment", account_number="missing", amount_kopecks=100,
                           status="pending", paid_at=now)),
            (Incident, dict(id="orphan_incident", address_id="missing", status="open", title="Test",
                            description="Test", started_at=now)),
            (CustomerNoteRecord, dict(customer_id="missing", author_id="author", author_name="Test",
                                      text="Test", created_at=now)),
            (CustomerNoteRecord, dict(customer_id="customer_100042", author_id="missing", author_name="Test",
                                      text="Test", created_at=now)),
        ):
            with self.subTest(table=table, values=values):
                with self.assertRaises(IntegrityError), self.db.begin():
                    self.db.execute(insert(table), values)

        statements = []

        def capture(_, __, statement, *args):
            statements.append(statement)

        engine = self.db.get_bind()
        event.listen(engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, engine, "before_cursor_execute", capture)
        with patch("app.api.customers.utc_now", return_value=now):
            first = create_note("customer_100042", CustomerNoteInput(text="First"), self.db, author)
            self.assertEqual(len(statements), 1)
            self.assertIn("INSERT INTO crm_customer_notes", statements[0])
            second = create_note("customer_100042", CustomerNoteInput(text="Second"), self.db, author)
        with self.assertRaises(HTTPException) as missing:
            create_note("missing", CustomerNoteInput(text="Missing"), self.db, author)
        self.assertEqual(missing.exception.status_code, 404)
        self.assertEqual(self.db.scalars(select(CustomerNoteRecord.id).order_by(CustomerNoteRecord.id)).all(),
                         [first.id, second.id])
        self.assertEqual(list_notes("customer_100042", self.db), [second, first])

    def test_customer_search_and_pagination(self):
        seed_crm(self.db)
        for query, expected in (
            ("ПЕТРОВА Анна", "customer_100042"),
            ("8-000-000-00-42", "customer_100042"),
            ("100047", "customer_100046"),
            ("Ковалева", "customer_100048"),
        ):
            with self.subTest(query=query):
                result = list_customers(self.db, query, None, "name", False, 20, 0)
                self.assertEqual([customer.id for customer in result.items], [expected])

        result = list_customers(self.db, None, "active", "balance", True, 1, 1)
        self.assertEqual(result.total, 7)
        self.assertEqual([customer.id for customer in result.items], ["customer_100042"])
        tail = list_customers(self.db, None, None, "name", False, 10, 10)
        self.assertEqual(tail.total, 12)
        self.assertEqual(len(tail.items), 2)
        self.assertEqual(list_customers(self.db, "%", None, "name", False, 20, 0).total, 0)

    def test_account_details_and_latest_contact(self):
        self.db.add(Customer(id="no_accounts", full_name="Клиент без счёта", phone="+7", status="inactive"))
        self.db.add(CallRecord(
            id="check", customer_id="customer_100046", account_number="100047",
            started_at=datetime(2026, 11, 27, 12), status="completed", outcome="answered",
        ))
        customer = get_customer(self.db, "customer_100046")
        self.assertEqual(customer.last_contact_at, datetime(2026, 11, 27, 12, tzinfo=UTC))
        self.assertEqual(customer.account_count, 2)
        first, second = customer.accounts
        self.assertEqual([first.number, second.number], ["100046", "100047"])
        self.assertEqual([payment.id for payment in first.payments], ["payment_100046"])
        self.assertEqual([payment.id for payment in second.payments], ["payment_100047"])
        self.assertEqual(first.active_incidents, [])
        self.assertEqual([incident.id for incident in second.active_incidents], ["NET-104"])
        self.assertEqual(get_customer(self.db, "no_accounts").accounts, [])
        self.assertIsNone(get_customer(self.db, "missing"))

    def test_customer_notes_persist_and_are_scoped_to_customer(self):
        author = CurrentUser(
            id="manager_test", username="manager", full_name="Руководитель SkyNet",
            role="manager", employee_id=None, company="SkyNet",
        )
        self.db.add(UserRecord(**author.model_dump(), password_hash="test", demo_only=True))
        self.db.commit()
        self.assertEqual(list_notes("customer_100042", self.db), [])

        first = create_note("customer_100042", CustomerNoteInput(text="  Проверили платёж.  "), self.db, author)
        second = create_note("customer_100042", CustomerNoteInput(text="Перезвонить клиенту."), self.db, author)
        with Session(self.db.get_bind()) as reader:
            self.assertEqual(list_notes("customer_100042", reader), [second, first])
            self.assertEqual(list_notes("customer_100046", reader), [])
        self.assertEqual(first.text, "Проверили платёж.")
        self.assertEqual(first.author_name, author.full_name)
        self.assertEqual(first.created_at.tzinfo, UTC)

        for invalid in ("   ", "а" * 4001):
            with self.assertRaises(ValidationError):
                CustomerNoteInput(text=invalid)
        for operation in (list_notes, create_note):
            with self.assertRaises(HTTPException) as error:
                if operation is list_notes:
                    operation("missing", self.db)
                else:
                    operation("missing", CustomerNoteInput(text="Заметка"), self.db, author)
            self.assertEqual(error.exception.status_code, 404)


class CrmFileDatabaseTest(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "crm.sqlite3"
        self.engine = create_engine(URL.create("sqlite+pysqlite", database=str(self.path)))
        self.addCleanup(self.engine.dispose)
        event.listen(self.engine, "connect", configure_connection)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        Base.metadata.create_all(self.engine)
        self.author = CurrentUser(id="author", username="author", full_name="Test", role="manager",
                                  employee_id=None, company=None)
        with Session(self.engine) as db, db.begin():
            seed_crm(db)
            db.add(UserRecord(**self.author.model_dump(), password_hash="test", demo_only=True))

    def test_index_upgrade_is_repeatable_and_preserves_rows(self):
        indexes = {
            "ix_accounts_address_id", "ix_accounts_tariff_id", "ix_calls_customer_started",
            "ix_tickets_customer_created", "ix_incidents_address_status_started", "ix_payments_account_paid",
        }
        with Session(self.engine) as db:
            note = create_note("customer_100042", CustomerNoteInput(text="Keep this"), db, self.author)
            customer = get_customer(db, "customer_100042")
        with self.engine.begin() as connection:
            for index in indexes:
                connection.exec_driver_sql(f"DROP INDEX {index}")
            missing = schema.missing_schema(inspect(connection))
            self.assertEqual({item.rsplit(".", 1)[-1] for item in missing}, indexes)

        with (
            patch.object(schema, "engine", self.engine),
            patch.object(schema, "DATABASE_PATH", str(self.path)),
            patch.object(schema, "enable_wal"),
        ):
            for _ in range(2):
                schema.initialize()
                schema.require_schema()
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("PRAGMA integrity_check").scalar(), "ok")
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
        with Session(self.engine) as db:
            self.assertEqual(list_notes("customer_100042", db), [note])
            self.assertEqual(get_customer(db, "customer_100042"), customer)

    def test_concurrent_notes_commit_once_each(self):
        def write(index):
            with Session(self.engine) as db:
                return create_note("customer_100042", CustomerNoteInput(text=f"Note {index}"), db, self.author)

        with ThreadPoolExecutor(max_workers=4) as workers:
            notes = list(workers.map(write, range(16)))
        self.assertEqual(len({note.id for note in notes}), 16)
        with Session(self.engine) as db:
            self.assertCountEqual(list_notes("customer_100042", db), notes)
