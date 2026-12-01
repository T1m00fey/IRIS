"""Recovery drill against real SQLite files and the Core and Voice applications."""

import asyncio
import http.cookiejar
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from aiohttp.test_utils import TestClient, TestServer


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts/iris_backup.py"
sys.path.insert(0, str(ROOT / "voice/app"))
sys.path.insert(0, str(ROOT / "voice/tests"))
from db_backend import Database, create_backend
from test_iris import SCHEMA as VOICE_FIXTURE


class RecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = ROOT / "backups"
        work.mkdir(mode=0o700, exist_ok=True)
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="recovery-test-", dir=work)))
        cls.age = os.environ.get("IRIS_TEST_AGE", "age")
        keygen = os.environ.get("IRIS_TEST_AGE_KEYGEN", "age-keygen")
        if not shutil.which(cls.age) or not shutil.which(keygen):
            raise RuntimeError("Install age and age-keygen or set IRIS_TEST_AGE and IRIS_TEST_AGE_KEYGEN")
        cls.key = cls.base / "test.key"
        cls.wrong_key = cls.base / "wrong.key"
        for key in (cls.key, cls.wrong_key):
            subprocess.run([keygen, "-o", str(key)], capture_output=True, check=True, timeout=10)
        cls.recipient = subprocess.check_output([keygen, "-y", str(cls.key)], text=True, timeout=10).strip()
        cls.store = cls.base / "store"
        cls.core = cls.base / "core-source.sqlite3"
        cls.voice = cls.base / "voice-source.sqlite3"
        cls.config = cls.base / ".env"
        cls.config.write_bytes(b"IRIS_VOICE_TOKEN=synthetic-recovery-token\n")
        cls.sound = cls.base / "prompt.wav"
        shutil.copyfile(ROOT / "voice/app/handoff_audio/consent.wav", cls.sound)
        cls.environment = {
            **os.environ, "PYTHONPATH": str(ROOT / "backend"), "DATABASE_PATH": str(cls.core),
            "IRIS_DB_PATH": str(cls.voice), "IRIS_DEMO": "0", "IRIS_CONTACT_CENTER": "1",
            "IRIS_SECURE_COOKIE": "0", "IRIS_MANAGER_PASSWORD": "recovery-fixture-password",
            "IRIS_VOICE_TOKEN": "synthetic-recovery-token", "IRIS_BROWSER_AUDIO_UPSTREAM": "",
        }
        cls.environment.pop("IRIS_OPERATOR_PASSWORD", None)
        subprocess.run([sys.executable, "-m", "app.core.contact_center.initialize"], cwd=ROOT,
                       env=cls.environment, check=True, timeout=30)
        with closing(sqlite3.connect(cls.voice)) as db, db:
            db.executescript(VOICE_FIXTURE)
        Database(cls.voice).initialize()

        cls.revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with closing(sqlite3.connect(cls.core)) as core, closing(sqlite3.connect(cls.voice)) as voice:
            for db in (core, voice):
                assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
                db.execute("PRAGMA wal_autocheckpoint=0")

            cls.older = Path(cls.create_snapshot().stdout.strip())
            core.execute("INSERT INTO customers VALUES (?, ?, ?, ?)",
                         ("recovered-customer", "Синтетический клиент", "+70000000042", "active"))
            core.commit()
            voice.execute("UPDATE account_balances SET balance_rub=321 WHERE customer_id='a'")
            voice.commit()
            for path in (cls.core, cls.voice):
                assert path.with_name(path.name + "-wal").stat().st_size > 32
            with closing(sqlite3.connect(cls.core)) as writer:
                writer.execute("INSERT INTO customers VALUES ('uncommitted', 'Uncommitted', '+70000000043', 'active')")
                started = monotonic()
                cls.latest = Path(cls.create_snapshot().stdout.strip())
                cls.backup_seconds = monotonic() - started

            core.execute("UPDATE customers SET full_name='After backup' WHERE id='recovered-customer'")
            core.commit()
            voice.execute("UPDATE account_balances SET balance_rub=999 WHERE customer_id='a'")
            voice.commit()

    @classmethod
    def cli(cls, *options, check=True):
        return subprocess.run([sys.executable, str(CLI), "--age", cls.age, *map(str, options)],
                              env=cls.environment, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", check=check, timeout=30)

    @classmethod
    def create_snapshot(cls, check=True):
        return cls.cli("backup", "--store", cls.store, "--scratch", cls.base, "--revision", cls.revision,
                       "--recipient", cls.recipient, "--file", f"voice.env={cls.config}",
                       "--file", f"consent.wav={cls.sound}", check=check)

    def restore(self, archive, target, identity=None, check=True):
        return self.cli("restore", "--archive", archive, "--identity", identity or self.key,
                        "--target", target, check=check)

    @staticmethod
    def sql(path, statement):
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute(statement).fetchall()

    def test_recovery_after_both_databases_are_damaged(self):
        damaged = self.base / "damaged"
        damaged.mkdir()
        for source in (self.core, self.voice):
            copy = damaged / source.name
            shutil.copyfile(source, copy)
            with copy.open("r+b") as writer:
                writer.write(b"\0" * 512)
            with self.assertRaises(sqlite3.DatabaseError):
                self.sql(copy, "PRAGMA integrity_check")
        with self.assertRaises(sqlite3.DatabaseError):
            self.sql(damaged / self.core.name, "SELECT id FROM customers")

        target = self.base / "restored"
        started = monotonic()
        self.restore(self.latest, target)
        restore_seconds = monotonic() - started
        core, voice = target / "core.sqlite3", target / "voice.sqlite3"
        self.assertEqual(self.sql(self.core, "SELECT full_name FROM customers"), [("After backup",)])
        self.assertEqual(self.sql(self.voice, "SELECT balance_rub FROM account_balances"), [(999,)])
        self.assertEqual(self.sql(core, "SELECT id,full_name FROM customers"),
                         [("recovered-customer", "Синтетический клиент")])
        self.assertEqual(self.sql(voice, "SELECT balance_rub FROM account_balances"), [(321,)])
        for source, restored in ((self.core, core), (self.voice, voice)):
            self.assertEqual(self.sql(source, "SELECT sql FROM sqlite_master ORDER BY name"),
                             self.sql(restored, "SELECT sql FROM sqlite_master ORDER BY name"))
        self.assertEqual((target / "files/voice.env").read_bytes(), self.config.read_bytes())
        self.assertEqual((target / "files/consent.wav").read_bytes(), self.sound.read_bytes())
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            core_port = probe.getsockname()[1]
        core_url = f"http://127.0.0.1:{core_port}"
        restored_env = {**self.environment, "DATABASE_PATH": str(core), "IRIS_DB_PATH": str(voice),
                        "IRIS_CORE_URL": core_url, "IRIS_API_TARGET": core_url, "IRIS_E2E_URL": core_url,
                        "IRIS_BROWSER_AUDIO_PORT": "0"}
        log = self.base / "core-smoke.log"
        with log.open("w+") as output, subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(core_port)],
            cwd=ROOT, env=restored_env, stdout=output, stderr=subprocess.STDOUT,
        ) as core_process:
            try:
                self.check_core(core_url, core_process)
                asyncio.run(self.check_voice(voice))
            finally:
                core_process.terminate()
                core_process.wait(timeout=10)
        print(f"backup={self.backup_seconds:.3f}s restore={restore_seconds:.3f}s "
              f"recovery_and_api_checks={monotonic() - started:.3f}s "
              f"sqlite_bytes={core.stat().st_size + voice.stat().st_size} encrypted_bytes={self.latest.stat().st_size}",
              flush=True)

    def check_core(self, url, process):
        client = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        deadline = monotonic() + 15
        while True:
            try:
                with client.open(url + "/health/ready", timeout=2) as response:
                    health = json.load(response)
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["checks"]["database"], "ok")
                break
            except URLError:
                if process.poll() is not None or monotonic() > deadline:
                    self.fail((self.base / "core-smoke.log").read_text(errors="replace"))
                sleep(0.1)
        credentials = json.dumps({"username": "manager", "password": "recovery-fixture-password"}).encode()
        with client.open(Request(url + "/api/v1/auth/login", data=credentials,
                                 headers={"Content-Type": "application/json"}), timeout=5) as response:
            self.assertEqual(json.load(response)["role"], "manager")
        with client.open(url + "/api/v1/customers/recovered-customer", timeout=5) as response:
            self.assertEqual(json.load(response)["full_name"], "Синтетический клиент")

    async def check_voice(self, path):
        async with TestClient(TestServer(create_backend(path), host="127.0.0.1")) as client:
            body = {"call_id": "a" * 32, "phone": "+70000000001", "use_caller_phone": True}
            async with client.post("/internal/voice/start", json=body) as response:
                self.assertEqual((await response.json())["status"], "found")
            async with client.post("/internal/voice/balance", json={"call_id": body["call_id"]}) as response:
                self.assertEqual((await response.json())["data"]["balance_rub"], 321)

    def test_bad_key_corrupt_archive_and_fallback(self):
        broken = self.base / "ciphertext"
        broken.mkdir()
        archive = broken / self.latest.name
        content = self.latest.read_bytes()
        archive.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
        for copy, key in ((self.latest, self.wrong_key), (archive, self.key)):
            target = self.base / "rejected"
            result = self.restore(copy, target, key, check=False)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("age exited", result.stderr)
            self.assertFalse(target.exists())
        self.restore(self.older, target)
        self.assertEqual(self.sql(target / "core.sqlite3", "SELECT id FROM customers"), [])
        self.assertEqual(self.sql(target / "voice.sqlite3", "SELECT balance_rub FROM account_balances"), [(123,)])
        result = self.restore(self.latest, target, check=False)
        self.assertIn("target must not exist", result.stderr)
        self.assertEqual(self.sql(target / "voice.sqlite3", "SELECT balance_rub FROM account_balances"), [(123,)])

    def test_sha256_and_archive_members(self):
        directory = self.base / "repacked"
        directory.mkdir()
        plaintext = directory / "original.tar.gz"
        with plaintext.open("wb") as writer:
            subprocess.run([self.age, "-d", "-i", str(self.key), str(self.latest)], stdout=writer, check=True)
        for replace_name, error in (("files/voice.env", "Checksum"), ("../outside", "Unexpected archive entry")):
            with self.subTest(replace_name=replace_name):
                repacked = directory / "modified.tar.gz"
                with tarfile.open(plaintext) as original, tarfile.open(repacked, "w:gz") as modified:
                    for member in original:
                        with original.extractfile(member) as data:
                            if member.name == "files/voice.env":
                                member.name = replace_name
                                replacement = directory / "replacement"
                                replacement.write_bytes(b"X" * member.size)
                                with replacement.open("rb") as reader:
                                    modified.addfile(member, reader)
                            else:
                                modified.addfile(member, data)
                archive = directory / self.latest.name
                with archive.open("wb") as writer:
                    subprocess.run([self.age, "-r", self.recipient, str(repacked)], stdout=writer, check=True)
                result = self.restore(archive, directory / "restore", check=False)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(error, result.stderr)
                self.assertFalse((directory / "restore").exists())

    def test_verify_and_prune(self):
        manifest = json.loads(self.cli("verify", "--archive", self.latest, "--identity", self.key,
                                       "--scratch", self.base).stdout)
        self.assertEqual(manifest["revision"], self.revision)
        self.assertLessEqual(datetime.fromisoformat(manifest["started_at"]), datetime.now(timezone.utc))
        rotation = self.base / "rotation"
        rotation.mkdir()
        old = Path(shutil.copyfile(self.older, rotation / self.older.name))
        newest = Path(shutil.copyfile(self.latest, rotation / self.latest.name))
        unrelated = rotation / "keep.txt"
        unrelated.touch()
        command = ("prune", "--store", rotation, "--scratch", self.base, "--keep-last", 1, "--keep-days", 0)
        self.assertIn(f"Would delete {old}", self.cli(*command).stdout)
        self.assertTrue(old.exists())
        newest.write_bytes(newest.read_bytes()[:-1])
        result = self.cli(*command, "--apply", "--identity", self.key, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(old.exists())
        shutil.copyfile(self.latest, newest)
        self.cli(*command, "--apply", "--identity", self.key)
        self.assertEqual(set(rotation.iterdir()), {newest, unrelated})

    def test_backup_refuses_corruption_and_parallel_writer(self):
        damaged = self.base / "broken-source.sqlite3"
        damaged.write_bytes(b"not a database")
        existing = set(self.store.iterdir())
        result = self.cli("backup", "--core-db", damaged, "--store", self.store, "--scratch", self.base,
                          "--revision", self.revision, "--recipient", self.recipient,
                          "--file", f"voice.env={self.config}", check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(set(self.store.iterdir()), existing)

        orphaned = self.base / "orphaned-voice.sqlite3"
        shutil.copyfile(self.voice, orphaned)
        with closing(sqlite3.connect(orphaned)) as db, db:
            db.execute("INSERT INTO iris_payments VALUES ('orphan', 'missing', 1, 'credited', '2026-12-01')")
        result = self.cli("backup", "--voice-db", orphaned, "--store", self.store, "--scratch", self.base,
                          "--revision", self.revision, "--recipient", self.recipient,
                          "--file", f"voice.env={self.config}", check=False)
        self.assertIn("foreign_key_check failed", result.stderr)
        self.assertEqual(set(self.store.iterdir()), existing)

        lock = self.store / ".iris-backup.lock"
        lock.mkdir()
        try:
            result = self.create_snapshot(check=False)
            self.assertIn("Operation in progress", result.stderr)
        finally:
            lock.rmdir()
        self.assertEqual(set(self.store.iterdir()), existing)
