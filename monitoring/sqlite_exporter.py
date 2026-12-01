"""Publish an aggregate snapshot from the Core SQLite file in read-only mode."""

import argparse
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily

from .events import Component, Event, Result, configure_logging, emit


DEPARTMENTS = (
    "technical_support", "billing", "connection", "specialization_sales",
    "specialization_l1", "specialization_l2", "other",
)
QUEUE_STATES = ("waiting", "offered", "connecting", "connected")
ASSIGNMENT_STATES = ("offered", "accepted", "connected")
PRESENCE_STATES = ("available", "busy", "paused", "offline", "lunch", "wrap_up")


def department_label(value):
    return value if value in DEPARTMENTS else "other"


class ContactCenterCollector:
    def __init__(self, path: Path):
        self.uri = path.resolve().as_uri() + "?mode=ro"

    def snapshot(self):
        with closing(sqlite3.connect(self.uri, uri=True, timeout=0.5)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            calls = db.execute(
                "SELECT status, COUNT(*) FROM calls WHERE status IN ('ringing', 'active') GROUP BY status"
            ).fetchall()
            queues = db.execute("""
                SELECT department, state, COUNT(*),
                       MAX(0, (julianday('now') - julianday(MIN(queued_at))) * 86400)
                FROM cc_live_queue
                WHERE state IN ('waiting', 'offered', 'connecting', 'connected')
                GROUP BY department, state
            """).fetchall()
            assignments = db.execute("""
                SELECT state, COUNT(*) FROM cc_assignments
                WHERE state IN ('offered', 'accepted', 'connected') GROUP BY state
            """).fetchall()
            presence = db.execute("""
                SELECT employees.status, COUNT(*) FROM cc_workforce
                JOIN employees ON employees.id = cc_workforce.employee_id
                WHERE cc_workforce.role = 'operator' AND cc_workforce.on_shift = 1
                GROUP BY employees.status
            """).fetchall()
        return calls, queues, assignments, presence

    def collect(self):
        available = GaugeMetricFamily("iris_cc_snapshot_up", "Core SQLite aggregate snapshot succeeded")
        try:
            calls, queues, assignments, presence = self.snapshot()
        except sqlite3.Error:
            emit(Event.INTEGRATION_CHECK, Result.UNAVAILABLE)
            available.add_metric([], 0)
            yield available
            return
        available.add_metric([], 1)
        yield available

        for name, help_text, label, options, rows in (
            ("iris_calls", "Current calls in Core", "status", ("ringing", "active"), calls),
            ("iris_cc_assignments", "Current operator assignments in Core", "state", ASSIGNMENT_STATES, assignments),
            ("iris_cc_operators_on_shift", "On-shift operator states in Core", "status", PRESENCE_STATES, presence),
        ):
            metric = GaugeMetricFamily(name, help_text, labels=[label])
            counts = dict(rows)
            for option in options:
                metric.add_metric([option], counts.get(option, 0))
            yield metric

        depth = GaugeMetricFamily("iris_cc_queue_calls", "Current live-queue entries", labels=["department", "state"])
        oldest = GaugeMetricFamily(
            "iris_cc_queue_oldest_wait_seconds", "Oldest entry awaiting operator audio", labels=["department"],
        )
        counts = dict.fromkeys(((department, state) for department in DEPARTMENTS for state in QUEUE_STATES), 0)
        waiting = dict.fromkeys(DEPARTMENTS, 0.0)
        for department, state, count, age in queues:
            label = department_label(department)
            counts[label, state] += count
            if state != "connected" and age is not None:
                waiting[label] = max(waiting[label], age)
        for (department, state), count in counts.items():
            depth.add_metric([department, state], count)
        for department, age in waiting.items():
            oldest.add_metric([department], age)
        yield depth
        yield oldest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--port", type=int, default=19702)
    args = parser.parse_args()
    configure_logging(Component.MONITORING)
    registry = CollectorRegistry()
    registry.register(ContactCenterCollector(args.db))
    server, thread = start_http_server(args.port, addr="127.0.0.1", registry=registry)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        emit(Event.RUNTIME, Result.FAILED)
        raise SystemExit(1) from None
