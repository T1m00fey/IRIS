"""Application-facing contracts for corporate services. No vendor SDK types."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


class IntegrationError(Exception):
    """An adapter failure. Messages are safe to log without customer data."""


class Unavailable(IntegrationError):
    """Upstream could not answer. A timed-out write may have completed."""


class Conflict(IntegrationError):
    """An idempotency key was reused with a different command."""


@dataclass(frozen=True)
class Money:
    amount_minor: int
    currency: str


@dataclass(frozen=True)
class Customer:
    ref: str
    display_name: str


@dataclass(frozen=True)
class Account:
    ref: str
    customer_ref: str
    location_ref: str
    plan_code: str | None
    status: Literal["active", "suspended", "closed", "unknown"]


@dataclass(frozen=True)
class Payment:
    ref: str
    amount: Money
    status: Literal["pending", "posted", "failed", "reversed", "unknown"]
    occurred_at: datetime


@dataclass(frozen=True)
class Balance:
    value: Money
    as_of: datetime


@dataclass(frozen=True)
class Offer:
    code: str
    name: str
    segment: str
    recurring_price: Money


@dataclass(frozen=True)
class Coverage:
    status: Literal["available", "unavailable", "unknown"]
    offer_codes: tuple[str, ...] = ()
    checked_at: datetime | None = None


@dataclass(frozen=True)
class CatalogSnapshot:
    verified_at: datetime
    offers: tuple[Offer, ...]


@dataclass(frozen=True)
class Incident:
    ref: str
    title: str
    status: Literal["open", "investigating", "resolved", "unknown"]
    started_at: datetime


@dataclass(frozen=True)
class TicketDraft:
    category_code: str
    summary: str
    customer_ref: str | None = None


@dataclass(frozen=True)
class CallCommand:
    call_ref: str
    action: Literal["transfer", "hold", "resume", "end"]
    destination_ref: str | None = None


@dataclass(frozen=True)
class CallEvent:
    event_ref: str
    call_ref: str
    kind: Literal["started", "connected", "ended", "failed"]
    occurred_at: datetime


class CRM(Protocol):
    async def find_by_phone(self, phone_e164: str) -> tuple[Customer, ...]: ...
    async def list_accounts(self, customer_ref: str) -> tuple[Account, ...]: ...


class Billing(Protocol):
    async def get_balance(self, account_ref: str) -> Balance | None: ...
    async def recent_payments(self, account_ref: str, *, limit: int) -> tuple[Payment, ...]: ...


class Catalog(Protocol):
    async def list_offers(self, segment: str) -> CatalogSnapshot: ...
    async def check_coverage(self, location_ref: str) -> Coverage: ...


class IncidentDirectory(Protocol):
    async def list_active(self, location_ref: str) -> tuple[Incident, ...]: ...


class Helpdesk(Protocol):
    async def create_ticket(self, draft: TicketDraft, *, idempotency_key: str) -> str: ...


class Telephony(Protocol):
    async def submit(self, command: CallCommand, *, idempotency_key: str) -> str: ...


class CallEventHandler(Protocol):
    async def handle_call_event(self, event: CallEvent) -> None: ...
