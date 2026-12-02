import json
import logging
import os
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.error import URLError
from urllib.request import Request, urlopen


logger = logging.getLogger(__name__)
_CACHE_TTL_SECONDS = 60.0
_cache_lock = Lock()
_vault_cache: tuple[float, dict[str, str]] | None = None


def reset_secret_cache() -> None:
    """Clear cached Vault secrets (used by tests)."""
    global _vault_cache
    with _cache_lock:
        _vault_cache = None


def _read_vault_secrets() -> dict[str, str]:
    global _vault_cache
    addr = os.getenv("VAULT_ADDR", "").strip().rstrip("/")
    token = os.getenv("VAULT_TOKEN", "").strip()
    if not addr or not token:
        return {}

    now = monotonic()
    with _cache_lock:
        if _vault_cache is not None and now - _vault_cache[0] < _CACHE_TTL_SECONDS:
            return _vault_cache[1]

    mount = os.getenv("VAULT_KV_MOUNT", "secret").strip("/")
    path = os.getenv("VAULT_SECRET_PATH", "iris").strip("/")
    url = f"{addr}/v1/{mount}/data/{path}"
    req = Request(url, headers={"X-Vault-Token": token, "Accept": "application/json"})
    try:
        with urlopen(req, timeout=2.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        raw = payload.get("data", {}).get("data", {})
        parsed = {str(k): str(v) for k, v in raw.items() if v is not None}
    except (OSError, URLError, ValueError, KeyError) as exc:
        logger.warning("vault_secret_read_failed", extra={"error": str(exc)})
        return {}

    with _cache_lock:
        _vault_cache = (now, parsed)
    return parsed


def _read_file_secret(name: str) -> str | None:
    explicit = os.getenv(f"{name}_FILE")
    candidates = [Path(explicit)] if explicit else [
        Path("/run/secrets") / name,
        Path("/run/secrets") / name.lower(),
    ]
    for path in candidates:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    return None


def get_secret(name: str, default: str | None = None) -> str | None:
    """Resolve a secret from HashiCorp Vault KV v2, mounted secret files, or env."""
    vault_data = _read_vault_secrets()
    if name in vault_data:
        return vault_data[name]

    file_value = _read_file_secret(name)
    if file_value is not None:
        return file_value

    return os.getenv(name, default)
