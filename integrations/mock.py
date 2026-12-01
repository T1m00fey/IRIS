"""Deterministic, in-memory test doubles with no I/O or environment reads."""

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Generic, TypeVar

from .config import ProductConfig
from .ports import (
    Account, Balance, Billing, CallCommand, Catalog, CatalogSnapshot, Conflict,
    Coverage, CRM, Customer, Helpdesk, Incident, IncidentDirectory, Money, Offer,
    Payment, Telephony, TicketDraft, Unavailable,
)


FIXTURE_PHONE = "+12025550101"
FIXTURE_CUSTOMER = "mock-customer-1"
FIXTURE_ACCOUNT = "mock-account-1"
FIXTURE_LOCATION = "mock-location-1"
FIXTURE_OFFER = "mock-plan"
FIXTURE_TIME = datetime(2026, 1, 15, 10, tzinfo=timezone.utc)


class MockCRM:
    async def find_by_phone(self, phone_e164: str) -> tuple[Customer, ...]:
        return (Customer(FIXTURE_CUSTOMER, "Тестовый клиент"),) if phone_e164 == FIXTURE_PHONE else ()

    async def list_accounts(self, customer_ref: str) -> tuple[Account, ...]:
        if customer_ref != FIXTURE_CUSTOMER:
            return ()
        return (Account(FIXTURE_ACCOUNT, customer_ref, FIXTURE_LOCATION, FIXTURE_OFFER, "active"),)


@dataclass(frozen=True)
class MockBilling:
    currency: str

    async def get_balance(self, account_ref: str) -> Balance | None:
        if account_ref != FIXTURE_ACCOUNT:
            return None
        return Balance(Money(4500, self.currency), FIXTURE_TIME)

    async def recent_payments(self, account_ref: str, *, limit: int) -> tuple[Payment, ...]:
        if limit < 1:
            raise ValueError("payment limit must be positive")
        if account_ref != FIXTURE_ACCOUNT:
            return ()
        return (Payment("mock-payment-1", Money(2000, self.currency), "posted", FIXTURE_TIME),)


@dataclass(frozen=True)
class MockCatalog:
    offer: Offer

    async def list_offers(self, segment: str) -> CatalogSnapshot:
        offers = (self.offer,) if self.offer.segment == segment else ()
        return CatalogSnapshot(FIXTURE_TIME, offers)

    async def check_coverage(self, location_ref: str) -> Coverage:
        if location_ref != FIXTURE_LOCATION:
            return Coverage("unknown")
        return Coverage("available", (self.offer.code,), FIXTURE_TIME)


class MockIncidents:
    async def list_active(self, location_ref: str) -> tuple[Incident, ...]:
        if location_ref != FIXTURE_LOCATION:
            return ()
        return (Incident("mock-incident-1", "Учебный сбой", "investigating", FIXTURE_TIME),)


Payload = TypeVar("Payload", CallCommand, TicketDraft)


class _Receipts(Generic[Payload]):
    def __init__(self, prefix: str):
        self._prefix = prefix
        self._entries: dict[str, tuple[Payload, str]] = {}
        self._lock = Lock()

    def record(self, key: str, payload: Payload) -> str:
        if not key or key != key.strip():
            raise ValueError("a non-empty idempotency key without surrounding whitespace is required")
        with self._lock:
            previous = self._entries.get(key)
            if previous is not None:
                original, receipt = previous
                if original != payload:
                    raise Conflict("command does not match the existing receipt")
                return receipt
            receipt = f"{self._prefix}-{len(self._entries) + 1}"
            self._entries[key] = (payload, receipt)
            return receipt


class MockHelpdesk:
    def __init__(self):
        self._receipts = _Receipts[TicketDraft]("mock-ticket")

    async def create_ticket(self, draft: TicketDraft, *, idempotency_key: str) -> str:
        return self._receipts.record(idempotency_key, draft)


class MockTelephony:
    def __init__(self):
        self._receipts = _Receipts[CallCommand]("mock-command")

    async def submit(self, command: CallCommand, *, idempotency_key: str) -> str:
        if (command.action == "transfer") != bool(command.destination_ref):
            raise ValueError("only transfer requires a destination")
        return self._receipts.record(idempotency_key, command)


@dataclass(frozen=True)
class UnavailableBilling:
    """Billing double for exercising the caller's dependency-failure path."""

    async def get_balance(self, account_ref: str) -> Balance | None:
        raise Unavailable("billing unavailable")

    async def recent_payments(self, account_ref: str, *, limit: int) -> tuple[Payment, ...]:
        raise Unavailable("billing unavailable")


@dataclass(frozen=True)
class Adapters:
    crm: CRM | None
    billing: Billing | None
    telephony: Telephony | None
    catalog: Catalog | None
    incidents: IncidentDirectory | None
    helpdesk: Helpdesk | None


def build_mock_adapters(profile: ProductConfig) -> Adapters:
    bindings = profile.adapters
    currency = profile.organization.currency
    catalog = None
    if bindings.catalog == "mock":
        offer = Offer(FIXTURE_OFFER, "Учебное предложение", profile.catalog.segments[0], Money(1200, currency))
        catalog = MockCatalog(offer)
    return Adapters(
        crm=MockCRM() if bindings.crm == "mock" else None,
        billing=MockBilling(currency) if bindings.billing == "mock" else None,
        telephony=MockTelephony() if bindings.telephony == "mock" else None,
        catalog=catalog,
        incidents=MockIncidents() if bindings.incidents == "mock" else None,
        helpdesk=MockHelpdesk() if bindings.helpdesk == "mock" else None,
    )
