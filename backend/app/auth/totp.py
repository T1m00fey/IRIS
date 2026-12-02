import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


TOTP_DIGITS = 6
TOTP_STEP_SECONDS = 30


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Generate a Base32-encoded TOTP shared secret without padding."""
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def totp_uri(secret: str, username: str, issuer: str = "IRIS") -> str:
    label = quote(f"{issuer}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits={TOTP_DIGITS}&period={TOTP_STEP_SECONDS}"


def _decode_base32(secret: str) -> bytes:
    normalized = secret.strip().replace(" ", "").upper()
    padding = "=" * ((8 - len(normalized) % 8) % 8)
    return base64.b32decode(normalized + padding, casefold=True)


def totp_code(secret: str, for_time: float | None = None, step_offset: int = 0) -> str:
    key = _decode_base32(secret)
    timestamp = time.time() if for_time is None else for_time
    counter = int(timestamp // TOTP_STEP_SECONDS) + step_offset
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10 ** TOTP_DIGITS):0{TOTP_DIGITS}d}"


def verify_totp(secret: str | None, code: str | None, for_time: float | None = None, window: int = 1) -> bool:
    if not secret or not code:
        return False
    candidate = code.strip()
    if len(candidate) != TOTP_DIGITS or not candidate.isdigit():
        return False
    for offset in range(-window, window + 1):
        if hmac.compare_digest(totp_code(secret, for_time=for_time, step_offset=offset), candidate):
            return True
    return False
