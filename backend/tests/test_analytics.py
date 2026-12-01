from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.api.analytics import get_analytics
from app.api.contact_center import analytics as contact_center_analytics
from app.api.manager import company_analytics
from app.api.operator import personal_analytics
from app.core.contact_center.models import AssignmentRecord, DepartmentRecord
from app.core.crm_models import Customer
from app.core.operations import get_dashboard
from app.core.operations_models import CallRecord, EmployeeRecord, TicketRecord
from app.core.schemas import Department, EmployeeStatus, TicketStatus


class AnalyticsTest(TestCase):
    def setUp(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Customer.metadata.create_all(engine)
        self.db = self.enterContext(Session(engine))

    def test_empty_and_populated_workload(self):
        empty = get_analytics(self.db)
        self.assertEqual(empty.employees_online, 0)
        self.assertIsNone(empty.average_wait_seconds)
        self.assertEqual([row.department for row in empty.departments], list(Department))
        self.assertTrue(all(row.queued == row.in_progress == row.online == 0 for row in empty.departments))

        created_at = datetime(2026, 11, 27, 12)
        queued_at = created_at + timedelta(minutes=7)
        support, billing, connection = Department
        self.db.add_all([
            EmployeeRecord(id="e1", full_name="Анна", department=support, status=EmployeeStatus.AVAILABLE,
                           updated_at=created_at),
            EmployeeRecord(id="e2", full_name="Максим", department=billing, status=EmployeeStatus.PAUSED,
                           updated_at=created_at),
            EmployeeRecord(id="e3", full_name="Ирина", department=connection, status=EmployeeStatus.OFFLINE,
                           updated_at=created_at),
        ])
        for ticket_id, department, status, wait in (
            ("t1", support, TicketStatus.QUEUED, None),
            ("t2", support, TicketStatus.IN_PROGRESS, 60),
            ("t3", billing, TicketStatus.CLOSED, 120),
            ("t4", billing, TicketStatus.CLOSED, -30),
        ):
            self.db.add(TicketRecord(
                id=ticket_id, department=department, status=status, priority="normal", title="Учебное обращение",
                summary="Обращение для проверки аналитики", created_at=created_at, queued_at=queued_at,
                started_at=queued_at + timedelta(seconds=wait) if wait is not None else None,
            ))

        analytics = get_analytics(self.db)
        self.assertEqual(analytics.employees_online, 2)
        self.assertEqual(analytics.average_wait_seconds, 90)
        self.assertEqual(
            [(row.department, row.queued, row.in_progress, row.online) for row in analytics.departments],
            [(support, 1, 1, 1), (billing, 0, 0, 1), (connection, 0, 0, 0)],
        )

    def test_moscow_boundaries_weighted_averages_and_ticket_cohorts(self):
        self.db.add(DepartmentRecord(code="billing", name="Расчёты", enabled=False))
        self.db.execute(text("""
            INSERT INTO calls (id, department, status, outcome, started_at, connected_at, ended_at) VALUES
            ('previous', 'support', 'completed', 'answered', '2026-11-26 20:59:59.999999', '2026-11-26 21:00:00', '2026-11-26 21:00:01'),
            ('start', 'support', 'completed', 'answered', '2026-11-26 21:00:00', '2026-11-26 21:00:00.500000', '2026-11-26 21:00:01.000000'),
            ('middle', 'support', 'failed', 'unknown', '2026-11-27 12:00:00', '2026-11-27 12:00:10', '2026-11-27 12:01:00'),
            ('end', 'billing', 'completed', 'ticket_created', '2026-11-27 20:59:59.999999', '2026-11-27 21:00:20', '2026-11-27 21:02:00'),
            ('next', 'billing', 'ringing', 'unknown', '2026-11-27 21:00:00', NULL, NULL),
            ('early', NULL, 'abandoned', 'unknown', '2026-11-27 10:00:00', NULL, '2026-11-27 10:00:05'),
            ('live', 'support', 'active', 'unknown', '2026-11-27 13:00:00', '2026-11-27 13:00:01', NULL),
            ('invalid', 'support', 'failed', 'unresolved', '2026-11-27 14:00:00.900000', '2026-11-27 14:00:00.100000', '2026-11-27 14:00:05')
        """))
        self.db.execute(text("""
            INSERT INTO tickets (id, department, status, priority, title, summary, created_at, queued_at, started_at, closed_at) VALUES
            ('older', 'support', 'closed', 'normal', 'Тема', '', '2026-11-26 20:00:00', '2026-11-26 20:00:00', '2026-11-26 20:50:00', '2026-11-26 21:00:00'),
            ('queued', 'support', 'queued', 'normal', 'Тема', '', '2026-11-26 21:00:00', '2026-11-26 21:00:00', NULL, NULL),
            ('closed', 'billing', 'closed', 'normal', 'Тема', '', '2026-11-27 20:00:00', '2026-11-27 20:00:00', '2026-11-27 20:01:00', '2026-11-27 21:01:00'),
            ('working', 'billing', 'in_progress', 'normal', 'Тема', '', '2026-11-27 20:30:00', '2026-11-27 20:30:00', '2026-11-27 20:33:00', NULL),
            ('bad', 'billing', 'closed', 'normal', 'Тема', '', '2026-11-27 20:00:00', '2026-11-27 20:00:00', '2026-11-27 19:30:00', '2026-11-27 19:40:00')
        """))
        day = date(2026, 11, 27)
        report = company_analytics(self.db, day, day, hourly=True)
        self.assertEqual((report.total_calls, report.accepted_calls, report.abandoned_calls), (6, 4, 1))
        self.assertEqual((report.average_answer_seconds, report.average_duration_seconds), (8, 50))
        self.assertEqual(report.daily[0].hourly_calls, [1] + [0] * 12 + [1, 0, 1, 1, 1] + [0] * 5 + [1])
        self.assertEqual({row.outcome: row.count for row in report.outcomes}, {
            'answered': 1, 'unknown': 2, 'ticket_created': 1, 'unresolved': 1,
        })
        self.assertEqual((report.total_tickets, report.resolved_tickets, report.average_wait_seconds), (4, 1, 120))
        self.assertEqual(report.ticket_processing.model_dump(), dict(queued=1, in_progress=1, closed=2, average_seconds=3600))
        self.assertEqual(sum(row.total_calls for row in report.by_department), 6)
        billing = company_analytics(self.db, day, day, department="billing")
        self.assertEqual(billing.by_department[0].name, "Расчёты")
        self.assertEqual((billing.total_calls, billing.total_tickets, billing.resolved_tickets), (1, 3, 0))
        self.assertEqual(sum(row.count for row in get_dashboard(self.db).tickets_by_department), 5)

    def test_operator_counts_first_acceptance_and_unions_overlapping_connections(self):
        midnight = datetime(2026, 11, 26, 21)
        day = date(2026, 11, 27)

        def at(seconds):
            return midnight + timedelta(seconds=seconds)

        for key, end, status in [('cross', 20, 'completed'), ('retry', 65, 'completed'),
                                 ('no-bridge', 64, 'completed'), ('live', None, 'active'), ('stale', 110, 'failed')]:
            self.db.add(CallRecord(id=key, department='billing', status=status, outcome='unknown',
                                   started_at=at(-20), ended_at=at(end) if end is not None else None))
        for index, (call, employee, accepted, connected, ended, state) in enumerate([
            ('cross', 'e1', -8, -5, 20, 'ended'), ('cross', 'e1', 0, 0, 9, 'ended'),
            ('retry', 'e1', 25, 30, 50, 'ended'), ('retry', 'e1', 35, 40, 60, 'ended'),
            ('retry', 'e1', 62, 63, 65, 'ended'), ('retry', 'e2', 61, 61, 62, 'ended'),
            ('no-bridge', 'e1', 63, None, 64, 'failed'), ('live', 'e1', 80, 85, None, 'connected'),
            ('stale', 'e1', -1, 70, None, 'failed'),
            ('no-bridge', 'e1', 70, 72, 71, 'ended'),
        ]):
            self.db.add(AssignmentRecord(id=str(index), call_id=call, employee_id=employee, state=state,
                                         offered_at=at(accepted), accepted_at=at(accepted),
                                         connected_at=at(connected) if connected is not None else None,
                                         ended_at=at(ended) if ended is not None else None))
        for index in range(25):
            self.db.add(TicketRecord(id=f'case-{index}', call_id='retry' if index < 2 else None,
                                     assigned_employee_id='e2' if index == 24 else 'e1', department='billing',
                                     status='closed', priority='normal', title=' СЕТЬ ' if index % 2 else 'сеть',
                                     summary='', created_at=at(1), queued_at=at(1), started_at=at(2),
                                     closed_at=at(86_400) if index == 23 else at(5)))
        self.db.flush()
        with patch('app.api.operator.operations.utc_now', return_value=at(100)):
            personal = personal_analytics(self.db, 'e1', day, day)
        self.assertEqual((personal.accepted_calls, personal.resolved_tickets), (3, 23))
        self.assertEqual(personal.average_duration_seconds, 32)
        self.assertEqual(personal.line_seconds, 67)
        self.assertEqual([(row.outcome, row.count) for row in personal.outcomes], [('resolved', 1), ('unknown', 1)])
        self.assertEqual([row.id for row in personal.recent_calls], ['retry', 'cross'])
        self.assertEqual([row.count for row in personal.topics], [24])
        manager = company_analytics(self.db, day, day, department='billing', employee_id='e1')
        self.assertEqual((manager.accepted_calls, manager.resolved_tickets, manager.average_duration_seconds), (3, 23, 32))
        self.assertEqual(manager.daily[0].accepted_calls, personal.daily[0].accepted_calls)
        legacy = contact_center_analytics('e1', self.db)
        self.assertEqual((legacy.calls_handled, legacy.calls_finished, legacy.total_talk_seconds, legacy.average_talk_seconds),
                         (3, 2, 57, 29))

    def test_empty_report_and_inclusive_maximum_period(self):
        start, end = date(2024, 1, 1), date(2024, 12, 31)
        report = company_analytics(self.db, start, end)
        personal = personal_analytics(self.db, 'e1', start, end)
        self.assertEqual((len(report.daily), len(personal.daily)), (366, 366))
        self.assertEqual((report.total_calls, personal.line_seconds), (0, 0))
        self.assertIsNone(report.average_answer_seconds)
        self.assertIsNone(personal.average_duration_seconds)
        self.assertEqual((report.outcomes, personal.outcomes, personal.topics), ([], [], []))
