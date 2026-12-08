import json
import logging
import os

from pathlib import Path
from dataclasses import dataclass, field

from db_backend import DEPARTMENTS


PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"


def load_env():
    if not ENV_FILE.exists():
        return

    for line in ENV_FILE.read_text().splitlines():
        line = line.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


load_env()


def load_operator_endpoints():
    raw = os.getenv("IRIS_OPERATOR_ENDPOINTS", "").strip()
    if not raw:
        return {}
    try:
        entries = json.loads(raw)
        if isinstance(entries, dict) and all(
            key and isinstance(value, str) and value.startswith("PJSIP/")
            and len(value) > len("PJSIP/") and not any(char.isspace() for char in value)
            for key, value in entries.items()
        ):
            return entries
    except ValueError:
        pass
    logging.getLogger("iris").warning("IRIS_OPERATOR_ENDPOINTS must map employee IDs to PJSIP endpoints")
    return {}


@dataclass(frozen=True)
class Settings:
    ari_url: str = os.getenv(
        "ARI_URL",
        "http://127.0.0.1:8088/ari"
    )

    ari_username: str = os.getenv("IRIS_ARI_USERNAME", "")
    ari_password: str = os.getenv("IRIS_ARI_PASSWORD", "")
    ari_app: str = os.getenv("IRIS_ARI_APP", "iris")

    department_endpoints: dict[str, str] = field(default_factory=lambda: {
        name: os.getenv(f"IRIS_ENDPOINT_{name.upper()}", "")
        for name in DEPARTMENTS
    })

    operator_endpoints: dict[str, str] = field(default_factory=load_operator_endpoints)

    core_url: str = os.getenv("IRIS_CORE_URL", "").strip()
    voice_token: str = os.getenv("IRIS_VOICE_TOKEN", "").strip()
    browser_audio_port: int = int(os.getenv("IRIS_BROWSER_AUDIO_PORT") or "0")
    health_port: int = int(os.getenv("IRIS_VOICE_HEALTH_PORT") or "0")

    yc_api_key: str = os.getenv("YC_API_KEY", "")
    yc_folder_id: str = os.getenv("YC_FOLDER_ID", "")
    yc_prompt_id: str = os.getenv("YC_PROMPT_ID", "")
    yc_model: str = os.getenv("YC_MODEL", "speech-realtime-max-tts-live/latest")
    yc_connection_limit: int = int(os.getenv("IRIS_YANDEX_CONNECTION_LIMIT") or "100")


settings = Settings()
