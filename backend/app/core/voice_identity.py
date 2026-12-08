import argparse
import re
from datetime import timedelta
from getpass import getpass
from secrets import compare_digest
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.credentials import encode_password, verify_password
from app.core import call_ingest
from app.core.crm import caller_phone_digits, customer_for_caller_phone
from app.core.crm_models import Account, AccountVoicePin, Address
from app.core.operations import utc_now
from app.core.schemas import CallStatus
from app.database import SessionLocal


VerificationStatus = Literal["verified", "incorrect_pin", "verification_locked", "verification_unavailable"]


def pin_accounts(db: Session, customer_id: str):
    return db.execute(
        select(Account, AccountVoicePin)
        .join(AccountVoicePin, AccountVoicePin.account_number == Account.number)
        .where(Account.customer_id == customer_id).limit(2)
    ).all()


def given_name(full_name: str) -> str | None:
    parts = full_name.split()
    if not parts:
        return None
    if len(parts) == 3 and parts[2].casefold().endswith(("ич", "вна", "чна")):
        # CRM also stores Russian names in surname–given name–patronymic order.
        return parts[1]
    return parts[0]


def lookup(phone: str) -> tuple[bool, bool, str | None, str | None]:
    with SessionLocal() as db:
        customer = customer_for_caller_phone(db, caller_phone_digits(phone))
        if customer is None:
            return False, False, None, None
        addresses = db.scalars(
            select(Address.label).join(Account, Account.address_id == Address.id)
            .where(Account.customer_id == customer.id).limit(2),
        ).all()
        service_address = addresses[0] if len(addresses) == 1 else None
        return True, len(pin_accounts(db, customer.id)) == 1, given_name(customer.full_name), service_address


def verify(call_id: str, phone: str, pin: str) -> VerificationStatus:
    with call_ingest.write_session() as db:
        call = call_ingest.require_call(db, call_id)
        digits = caller_phone_digits(phone)
        forms = [digits]
        if len(digits) == 11 and digits.startswith("7"):
            forms.append(digits[1:])  # In-flight calls may still have the pre-migration digest.
        if call.status != CallStatus.ACTIVE or not call.caller_phone_digest or not any(
            supplied and compare_digest(supplied, call.caller_phone_digest)
            for supplied in map(call_ingest.caller_digest, forms)
        ):
            return "verification_unavailable"
        customer = customer_for_caller_phone(db, digits)
        if customer is None:
            return "verification_unavailable"
        matches = pin_accounts(db, customer.id)
        if len(matches) != 1:
            return "verification_unavailable"
        account, access = matches[0]
        now = utc_now()
        if access.locked_until and access.locked_until > now:
            return "verification_locked"
        if not verify_password(pin, access.password_hash):
            access.failures += 1
            if access.failures >= 3:
                access.failures = 0
                access.locked_until = now + timedelta(minutes=15)
                return "verification_locked"
            return "incorrect_pin"
        if not call_ingest.attach_verified_account(db, call, account):
            return "verification_unavailable"
        access.failures = 0
        access.locked_until = None
        return "verified"


def enroll(account_number: str, pin: str) -> None:
    if not re.fullmatch(r"[0-9]{6}", pin):
        raise ValueError("PIN должен содержать шесть цифр")
    password_hash = encode_password(pin)
    with call_ingest.write_session() as db:
        if db.get(Account, account_number) is None:
            raise ValueError("Лицевой счёт не найден")
        access = db.get(AccountVoicePin, account_number)
        if access is None:
            db.add(AccountVoicePin(account_number=account_number, password_hash=password_hash))
        else:
            access.password_hash = password_hash
            access.failures = 0
            access.locked_until = None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Настроить PIN голосовой проверки для счёта CRM")
    parser.add_argument("account_number")
    args = parser.parse_args()
    try:
        enroll(args.account_number, getpass("PIN (6 цифр): "))
    except ValueError as error:
        parser.exit(1, f"{error}\n")
