import os
import re
from base64 import urlsafe_b64decode
from binascii import Error as Base64Error
from hmac import compare_digest, digest
from time import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError


AccountField = Literal["balance_kopecks", "tariff_name", "latest_payment_status", "service_outage", "active_incidents"]
MAX_GRANT_LIFETIME = 300
MAX_GRANT_LENGTH = 4096
GRANT_PREFIX = b"iris:voice:crm-read:v1:"


class AccountGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    call_id: Annotated[str, StringConstraints(pattern=r"^call_[a-f0-9]{64}$")]
    customer_id: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    account_number: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    fields: Annotated[list[AccountField], Field(min_length=1, max_length=5)]
    iat: int
    exp: int


def signing_key() -> bytes | None:
    secret = os.getenv("IRIS_VOICE_PROVIDER_GRANT_KEY", "")
    if not secret:
        return None
    if not re.fullmatch(r"[a-fA-F0-9]{64}", secret):
        raise RuntimeError("IRIS_VOICE_PROVIDER_GRANT_KEY должен содержать 64 шестнадцатеричных символа")
    key = bytes.fromhex(secret)
    voice_token = os.getenv("IRIS_VOICE_TOKEN", "")
    if secret.lower() == voice_token.lower() or key == voice_token.encode():
        raise RuntimeError("Ключ разрешений провайдера должен отличаться от токена Voice")
    return key


def verify_grant(value: str | None, *, call_id: str, customer_id: str, account_number: str) -> set[AccountField]:
    if not value or len(value) > MAX_GRANT_LENGTH:
        return set()
    payload, _, signature = value.partition(".")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", payload) or not re.fullmatch(r"[a-f0-9]{64}", signature):
        return set()
    key = signing_key()
    if key is None or not compare_digest(signature, digest(key, GRANT_PREFIX + payload.encode("ascii"), "sha256").hex()):
        return set()
    try:
        grant = AccountGrant.model_validate_json(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (Base64Error, ValidationError):
        return set()

    now = time()
    if ((grant.call_id, grant.customer_id, grant.account_number) != (call_id, customer_id, account_number)
            or not grant.iat <= now < grant.exp or grant.exp - grant.iat > MAX_GRANT_LIFETIME):
        return set()
    return set(grant.fields)
