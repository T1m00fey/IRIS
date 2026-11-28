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

    yc_api_key: str = os.getenv("YC_API_KEY", "")
    yc_folder_id: str = os.getenv("YC_FOLDER_ID", "")
    yc_prompt_id: str = os.getenv("YC_PROMPT_ID", "")
    yc_model: str = os.getenv("YC_MODEL", "speech-realtime-max-tts-live/latest")


settings = Settings()
