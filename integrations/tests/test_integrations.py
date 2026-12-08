import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path

from pydantic import ValidationError

from integrations.config import ProductConfig, load_profile
from integrations.mock import FIXTURE_PHONE, UnavailableBilling, build_mock_adapters
from integrations.ports import CallCommand, Conflict, TicketDraft, Unavailable


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
ISP_PROFILE = EXAMPLES / "internet-provider.json"


class ProfileTests(unittest.TestCase):
    def test_profiles_use_different_taxonomies_and_bindings(self):
        isp = load_profile(ISP_PROFILE)
        service = load_profile(EXAMPLES / "service-company.json")
        self.assertNotEqual(isp.routing.fallback_department, service.routing.fallback_department)
        self.assertIsNotNone(build_mock_adapters(isp).billing)
        self.assertIsNone(build_mock_adapters(service).billing)
        self.assertIsNone(build_mock_adapters(service).catalog)

    def test_invalid_profiles_raise(self):
        changes = {
            "version": lambda data: data.update(schema_version=2),
            "version_boolean": lambda data: data.update(schema_version=True),
            "extra_field": lambda data: data.update(api_token="invalid-field"),
            "duplicate_department": lambda data: data["departments"].append(data["departments"][0]),
            "duplicate_category": lambda data: data["categories"].append(data["categories"][0]),
            "unknown_department": lambda data: data["categories"][0].update(department="unknown"),
            "unknown_fallback": lambda data: data["routing"].update(fallback_department="unknown"),
            "unknown_skill": lambda data: data["categories"][0].update(required_skills=["unknown"]),
            "invalid_timeout": lambda data: data["routing"].update(assignment_timeout_seconds=0),
            "unknown_binding": lambda data: data["adapters"].update(crm="some-sdk"),
            "missing_segment": lambda data: data["catalog"].update(segments=[]),
        }
        for case, change in changes.items():
            with self.subTest(case=case):
                profile = json.loads(ISP_PROFILE.read_text(encoding="utf-8"))
                change(profile)
                with self.assertRaises(ValidationError):
                    ProductConfig.model_validate_json(json.dumps(profile))


class MockTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapters = build_mock_adapters(load_profile(ISP_PROFILE))

    async def test_read_adapters_share_synthetic_references(self):
        crm, billing, catalog, incidents = (
            self.adapters.crm, self.adapters.billing, self.adapters.catalog, self.adapters.incidents,
        )
        self.assertEqual(await crm.find_by_phone("+12025550102"), ())
        customer, = await crm.find_by_phone(FIXTURE_PHONE)
        account, = await crm.list_accounts(customer.ref)
        balance = await billing.get_balance(account.ref)
        self.assertEqual((balance.value.amount_minor, balance.value.currency), (4500, "RUB"))
        payment, = await billing.recent_payments(account.ref, limit=1)
        self.assertEqual(payment.status, "posted")
        self.assertIsNone(await billing.get_balance("unknown"))
        snapshot = await catalog.list_offers("apartment")
        coverage = await catalog.check_coverage(account.location_ref)
        self.assertEqual(coverage.offer_codes, (snapshot.offers[0].code,))
        self.assertEqual((await catalog.check_coverage("unknown")).status, "unknown")
        incident, = await incidents.list_active(account.location_ref)
        self.assertEqual(incident.status, "investigating")
        with self.assertRaises(Unavailable):
            await UnavailableBilling().get_balance(account.ref)

    async def test_ticket_retries_return_one_reference_and_detect_conflicts(self):
        helpdesk = self.adapters.helpdesk
        draft = TicketDraft("internet_outage", "Учебное обращение")
        receipts = await asyncio.gather(*[
            helpdesk.create_ticket(draft, idempotency_key="ticket-1") for _ in range(3)
        ])
        self.assertEqual(len(set(receipts)), 1)
        with self.assertRaises(Conflict):
            await helpdesk.create_ticket(replace(draft, summary="Другое обращение"), idempotency_key="ticket-1")
        self.assertNotEqual(await helpdesk.create_ticket(draft, idempotency_key="ticket-2"), receipts[0])

    async def test_telephony_receipt_and_transfer_destination(self):
        telephony = self.adapters.telephony
        command = CallCommand("call-1", "transfer", "support")
        first = await telephony.submit(command, idempotency_key="transfer")
        self.assertEqual(await telephony.submit(command, idempotency_key="transfer"), first)
        with self.assertRaises(Conflict):
            await telephony.submit(replace(command, destination_ref="sales"), idempotency_key="transfer")
        with self.assertRaises(ValueError):
            await telephony.submit(replace(command, destination_ref=None), idempotency_key="bad-transfer")


if __name__ == "__main__":
    unittest.main()
