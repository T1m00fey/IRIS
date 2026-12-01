"""Read either example profile and exercise the enabled mock adapters."""

import argparse
import asyncio
from pathlib import Path

from integrations.config import load_profile
from integrations.mock import FIXTURE_PHONE, build_mock_adapters
from integrations.ports import CallCommand, TicketDraft


async def run(path: Path) -> None:
    profile = load_profile(path)
    adapters = build_mock_adapters(profile)
    category = profile.categories[0]
    print(profile.organization.name)
    print(f"{category.code} -> {category.department}")

    customer_ref = None
    if adapters.crm is not None:
        customer, = await adapters.crm.find_by_phone(FIXTURE_PHONE)
        customer_ref = customer.ref
        account, = await adapters.crm.list_accounts(customer.ref)
        if adapters.billing is not None:
            print("balance", await adapters.billing.get_balance(account.ref))
        if adapters.catalog is not None:
            print("coverage", await adapters.catalog.check_coverage(account.location_ref))
        if adapters.incidents is not None:
            print("incidents", await adapters.incidents.list_active(account.location_ref))
    if adapters.helpdesk is not None:
        draft = TicketDraft(category.code, "Учебное обращение", customer_ref)
        print("ticket", await adapters.helpdesk.create_ticket(draft, idempotency_key="demo-ticket"))
    if adapters.telephony is not None:
        command = CallCommand("demo-call", "transfer", category.department)
        print("command", await adapters.telephony.submit(command, idempotency_key="demo-transfer"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.profile))
