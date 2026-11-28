import argparse
import re
from datetime import timedelta
from getpass import getpass
from secrets import compare_digest
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.credentials import encode_password, verify_password
from app.core import call_ingest
from app.core.crm_models import Account, AccountVoicePin, Customer
from app.core.operations import utc_now
from app.core.schemas import CallStatus
from app.database import SessionLocal, phone_digits


VerificationStatus = Literal["verified", "incorrect_pin", "verification_locked", "verification_unavailable"]


def candidates(db: Session, phone: str):
    digits = phone_digits(phone)
    if not 7 <= len(digits) <= 15:
        return []
    return db.execute(
        select(Account, AccountVoicePin)
        .join(Customer, Customer.id == Account.customer_id)
        .outerjoin(AccountVoicePin, AccountVoicePin.account_number == Account.number)
        .where(func.phone_digits(Customer.phone) == digits)
    ).all()


def lookup(phone: str) -> tuple[bool, bool]:
    with SessionLocal() as db:
        accounts = candidates(db, phone)
        return bool(accounts), sum(pin is not None for _, pin in accounts) == 1


def verify(call_id: str, phone: str, pin: str) -> VerificationStatus:
    with call_ingest.write_session() as db:
        call = call_ingest.require_call(db, call_id)
        supplied = call_ingest.caller_digest(phone_digits(phone))
        if (call.status != CallStatus.ACTIVE or not supplied or not call.caller_phone_digest
                or not compare_digest(supplied, call.caller_phone_digest)):
            return "verification_unavailable"
        matches = [(account, access) for account, access in candidates(db, phone) if access is not None]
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
