import json
import sqlite3
import unittest
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.cost_analysis import core_usage, estimate


TOOLS = Path(__file__).resolve().parents[1]


class EstimateTests(unittest.TestCase):
    def setUp(self):
        self.model = json.loads(
            (TOOLS / 'cost_analysis.example.json').read_text(encoding='utf-8'), parse_float=Decimal,
        )

    def test_example_preserves_breakdown_and_unknowns(self):
        idle, cloud, *_ = estimate(self.model)
        self.assertIsNone(idle['included_cost_per_call'])
        self.assertIsNone(idle['included_cost_per_talk_minute'])
        self.assertNotIn('sip_inbound', idle['unpriced_charges'])
        self.assertEqual(cloud['included_monthly_by_category']['voice'], '4840.00')
        self.assertEqual(cloud['included_monthly_cost'], '8405.73')
        self.assertEqual(cloud['included_cost_per_call'], '8.41')
        self.assertEqual(cloud['included_cost_per_talk_minute'], '2.80')
        self.assertEqual(cloud['included_cost_per_1000_calls'], '8405.73')
        self.assertIn('sip_inbound', cloud['unpriced_charges'])

    def test_invoice_amount_is_used_once_and_retains_evidence(self):
        self.model['scenarios'] = self.model['scenarios'][:1]
        self.model['monthly_calls'] = [1000]
        self.model['rates']['sip_inbound'].update(value=Decimal('0.41'), status='observed', source='CDR fixture')
        inbound = next(charge for charge in self.model['common_charges'] if charge['name'] == 'sip_inbound')
        inbound.update(basis='month', quantity={'value': 3000, 'status': 'observed', 'source': 'CDR fixture'})
        result, = estimate(self.model)
        self.assertNotIn('sip_inbound', result['unpriced_charges'])
        self.assertEqual(result['included_monthly_by_category']['telephony'], '1520.00')
        self.assertEqual(result['included_monthly_cost'], '9635.73')
        line = next(charge for charge in result['charges'] if charge['name'] == 'sip_inbound')
        self.assertEqual(line['quantity']['status'], 'observed')


class CoreUsageTests(unittest.TestCase):
    def test_read_only_cohort_counts_real_call_markers_and_valid_durations(self):
        data_dir = TOOLS.parent / 'test-results'
        data_dir.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=data_dir) as temp:
            path = Path(temp) / 'core.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE calls (asterisk_managed, started_at, connected_at, ended_at)')
                db.executemany('INSERT INTO calls VALUES (?, ?, ?, ?)', [
                    (1, '2026-11-01 00:00:00', '2026-11-01 00:00:05', '2026-11-01 00:01:05.250'),
                    (1, '2026-11-30 23:59:20', '2026-11-30 23:59:59', '2026-12-01 00:00:29'),
                    (1, '2026-11-03 00:00:00', None, '2026-11-03 00:00:08'),
                    (1, '2026-11-04 00:00:00', '2026-11-04 00:00:10', None),
                    (1, '2026-11-05 00:00:00', '2026-11-05 00:00:10', '2026-11-05 00:00:09'),
                    (0, '2026-11-01 00:00:00', '2026-11-01 00:00:00', '2026-11-01 01:00:00'),
                    (1, '2026-12-01 00:00:00', '2026-12-01 00:00:01', '2026-12-01 00:00:39'),
                ])
                db.commit()

            before = path.read_bytes()
            result = core_usage(path, date(2026, 11, 1), date(2026, 12, 1))
            self.assertEqual(result['calls'], 5)
            self.assertEqual(result['calls_with_end'], 4)
            self.assertEqual(result['calls_with_connection'], 4)
            self.assertEqual(result['calls_with_valid_connected_duration'], 2)
            self.assertEqual(result['connected_seconds'], 90.25)
            self.assertEqual(result['mean_connected_seconds_per_timed_call'], 45.125)
            self.assertEqual(path.read_bytes(), before)
