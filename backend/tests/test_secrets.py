import io
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from app.secrets import get_secret, reset_secret_cache


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class SecretsTest(TestCase):
    def setUp(self):
        reset_secret_cache()

    def test_reads_from_explicit_file_before_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "voice_token"
            secret_file.write_text("file-secret-value\n", encoding="utf-8")
            with patch.dict(os.environ, {
                "IRIS_VOICE_TOKEN_FILE": str(secret_file),
                "IRIS_VOICE_TOKEN": "env-secret-value",
            }, clear=False):
                self.assertEqual(get_secret("IRIS_VOICE_TOKEN"), "file-secret-value")

    def test_reads_from_vault_kv_v2_and_caches(self):
        payload = {"data": {"data": {"IRIS_VOICE_TOKEN": "vault-secret-123"}}}
        with patch.dict(os.environ, {
            "VAULT_ADDR": "http://127.0.0.1:8200",
            "VAULT_TOKEN": "dev-token",
            "VAULT_SECRET_PATH": "iris",
        }, clear=False), patch("app.secrets.urlopen", return_value=_FakeHttpResponse(payload)) as mocked:
            self.assertEqual(get_secret("IRIS_VOICE_TOKEN"), "vault-secret-123")
            self.assertEqual(get_secret("IRIS_VOICE_TOKEN"), "vault-secret-123")
            self.assertEqual(mocked.call_count, 1)

    def test_falls_back_to_env_and_default(self):
        with patch.dict(os.environ, {"IRIS_CUSTOM_SECRET": "from-env"}, clear=False):
            self.assertEqual(get_secret("IRIS_CUSTOM_SECRET"), "from-env")
            self.assertEqual(get_secret("MISSING_SECRET", "fallback"), "fallback")
