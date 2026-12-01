"""Repeatable CRM benchmark with synthetic SQLite data and response checksums."""

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from tracemalloc import get_traced_memory, start, stop

from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import Session

from app.api.customers import CustomerNoteInput, create_note, list_notes
from app.auth import CurrentUser
from app.auth.models import UserRecord
from app.core.crm import get_customer, list_customers
from app.core.crm_models import Account, Address, Customer, Incident, Payment, Tariff
from app.core.operations_models import CallRecord, TicketRecord
from app.database import Base, configure_connection


AUTHOR = CurrentUser(id="benchmark", username="benchmark", full_name="Тест", role="manager",
                     employee_id=None, company=None)
START = datetime(2026, 1, 1)


def populate(engine, customers, histories, closed_incidents):
    Base.metadata.create_all(engine)
    with Session(engine) as db, db.begin():
        db.execute(insert(UserRecord), AUTHOR.model_dump() | {"password_hash": "unused", "demo_only": True})
        db.execute(insert(Tariff), dict(id="tariff", name="Тестовый", speed_mbps=100, monthly_fee_kopecks=50000))
        db.execute(insert(Address), [dict(id=f"address{i}", label=f"ул. Тестовая, {i}") for i in range(100)])
        for first in range(0, customers, 250):
            group = range(first, min(first + 250, customers))
            db.execute(insert(Customer), [
                dict(id=f"c{i:06d}", full_name=f"Тестовый Клиент {i:06d}", phone=f"+7999{i:07d}",
                     status="active" if i % 3 else "inactive") for i in group
            ])
            db.execute(insert(Account), [
                dict(number=f"a{i:06d}", customer_id=f"c{i:06d}", address_id=f"address{i % 100}",
                     tariff_id="tariff", balance_kopecks=i, service_status="active") for i in group
            ])
            db.execute(insert(CallRecord), [
                dict(id=f"call{i}_{j}", customer_id=f"c{i:06d}", account_number=f"a{i:06d}",
                     started_at=START + timedelta(minutes=i + j), status="completed", outcome="answered")
                for i in group for j in range(histories)
            ])
            db.execute(insert(TicketRecord), [
                dict(id=f"ticket{i}_{j}", customer_id=f"c{i:06d}", account_number=f"a{i:06d}",
                     department="billing", status="queued", priority="normal", title="Тест", summary="Тест",
                     created_at=START + timedelta(minutes=i + j, seconds=10), queued_at=START)
                for i in group for j in range(max(1, histories // 2))
            ])
        db.execute(insert(Payment), [
            dict(id=f"payment{i}", account_number="a000000", amount_kopecks=100, status="pending",
                 paid_at=START + timedelta(minutes=i)) for i in range(40)
        ])
        db.execute(insert(Incident), [
            dict(id=f"incident{i}", address_id="address0", title="Тест", description="x" * 200,
                 status="open" if i < 3 else "resolved", started_at=START + timedelta(minutes=i))
            for i in range(closed_incidents + 3)
        ])
        create_note("c000000", CustomerNoteInput(text="Тест"), db, AUTHOR)
    with engine.begin() as connection:
        connection.exec_driver_sql("ANALYZE")


def benchmark(engine, repeats, filter_query):
    statements = []

    def capture(_, __, statement, params, ___, ____):
        statements.append((statement, params))

    event.listen(engine, "before_cursor_execute", capture)
    results = {}

    def listing(db, query=None, sort="name", descending=False, offset=0):
        return list_customers(db, query, None, sort, descending, 20, offset).model_dump_json()

    for name, run in (
        ("list_name", listing),
        ("list_filtered", lambda db: listing(db, query=filter_query)),
        ("list_last_contact", lambda db: listing(db, sort="last_contact_at", descending=True)),
        ("list_balance", lambda db: listing(db, sort="balance", descending=True)),
        ("detail", lambda db: get_customer(db, "c000000").model_dump_json()),
        ("notes", lambda db: json.dumps([note.text for note in list_notes("c000000", db)])),
    ):
        durations = []
        response = None
        for iteration in range(repeats + 3):
            statements.clear()
            with Session(engine) as db:
                before = perf_counter()
                response = run(db)
                elapsed = (perf_counter() - before) * 1000
            if iteration >= 3:
                durations.append(elapsed)
        executed = list(statements)
        plans = []
        with engine.connect() as conn:
            for statement, params in executed:
                plans.append([row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)])
        statements.clear()
        with Session(engine) as db:
            start()
            try:
                run(db)
                peak = get_traced_memory()[1]
            finally:
                stop()
        results[name] = {
            "median_ms": round(median(durations), 3),
            "p95_ms": round(sorted(durations)[math.ceil(repeats * .95) - 1], 3),
            "sql_count": len(executed), "peak_traced_bytes": peak,
            "sha256": hashlib.sha256(response.encode()).hexdigest(), "plans": plans,
        }
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--customers", type=int, default=12000)
    parser.add_argument("--histories", type=int, default=20)
    parser.add_argument("--closed-incidents", type=int, default=5000)
    parser.add_argument("--repeats", type=int, default=25)
    parser.add_argument("--work-dir", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if min(args.customers, args.histories, args.repeats) < 1 or args.closed_incidents < 0:
        parser.error("Expected positive customers, histories and repeats, and nonnegative closed incidents")
    with TemporaryDirectory(dir=args.work_dir) as tmp:
        engine = create_engine(f"sqlite+pysqlite:///{Path(tmp) / 'benchmark.sqlite3'}")
        event.listen(engine, "connect", configure_connection)
        try:
            populate(engine, args.customers, args.histories, args.closed_incidents)
            result = benchmark(engine, args.repeats, f"Тестовый {args.customers - 1:06d}")
        finally:
            engine.dispose()
    fixture = {key: value for key, value in vars(args).items() if key != "work_dir"}
    print(json.dumps({"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
                      "fixture": fixture, "results": result}, indent=2))


if __name__ == "__main__":
    main()
