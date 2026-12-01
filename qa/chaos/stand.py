"""Start QA-owned loopback processes and keep their SQLite files separate."""

import json
import os
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "test-results" / "chaos"
API = "/api/v1"
VOICE = API + "/voice"
OPERATOR = API + "/operator"
TOKEN = "iris-local-chaos-voice"

SERVER = """
import os
import sys
from threading import Thread
from uvicorn import Config, Server

server = Server(Config('app.main:app', host='127.0.0.1', port=int(sys.argv[1]),
                       log_level='warning', timeout_graceful_shutdown=2))

def stop():
    if sys.stdin.readline().strip() == 'crash':
        os._exit(73)
    server.should_exit = True

Thread(target=stop, daemon=True).start()
server.run()
"""


def clean_env():
    prefixes = ("IRIS_", "DATABASE_", "YC_", "PYTHON", "VITE_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    return {key: val for key, val in os.environ.items() if not key.upper().startswith(prefixes)}


def reserve_port():
    listener = socket.socket()
    try:
        listener.bind(("127.0.0.1", 0))
    except OSError:
        listener.close()
        raise
    return listener


def open_local(url, *, method="GET", payload=None, headers=None, timeout=10):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = dict(headers or {})
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    return build_opener(ProxyHandler({})).open(request, timeout=timeout)


def wait_for(process, url, log):
    deadline = monotonic() + 20
    while process.poll() is None and monotonic() < deadline:
        try:
            with open_local(url, timeout=1):
                return
        except (URLError, TimeoutError):
            sleep(0.1)
    raise RuntimeError(f"Service startup failed for {url}\n{log.read_text(encoding='utf-8', errors='replace')[-5000:]}")


class Core:
    def __init__(self, directory, port):
        self.directory = directory
        self.database = directory / "core.sqlite3"
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.log = directory / "core.log"
        self.env = {
            **clean_env(),
            "PYTHONPATH": str(ROOT / "backend"),
            "PYTHONUTF8": "1",
            "DATABASE_PATH": str(self.database),
            "IRIS_DB_PATH": str(directory / "voice.sqlite3"),
            "IRIS_DEMO": "1",
            "IRIS_CONTACT_CENTER": "1",
            "IRIS_VOICE_TOKEN": TOKEN,
            "IRIS_CORE_URL": self.url,
            "IRIS_ASSIGNMENT_TIMEOUT_SECONDS": "60",
            "IRIS_CONNECTION_TIMEOUT_SECONDS": "60",
        }
        self.process = None

    def start(self):
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-c", SERVER, str(self.port)], cwd=self.directory, env=self.env,
                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
            )
        wait_for(self.process, self.url + "/health", self.log)

    def stop(self, *, crash=False):
        if self.process is None:
            return
        process, self.process = self.process, None
        with process.stdin:
            if crash:
                process.stdin.write(b"crash\n")
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        if crash and process.returncode != 73:
            raise RuntimeError(f"Expected abrupt Core exit, got {process.returncode}")

    def request(self, method, path, *, payload=None, headers=None):
        try:
            response = open_local(self.url + path, method=method, payload=payload, headers=headers)
        except HTTPError as error:
            response = error
        with response:
            data = response.read()
            if data and "application/json" in response.headers.get("Content-Type", ""):
                data = json.loads(data)
            return response.status, data, response.headers

    def login(self, role):
        status, data, headers = self.request("POST", API + "/auth/login", payload={
            "username": role, "password": "iris-" + role,
        })
        if status != 200:
            raise RuntimeError(f"Demo login failed ({status}): {data}")
        return {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}


@contextmanager
def local_core():
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        directory = Path(stack.enter_context(TemporaryDirectory(dir=ARTIFACTS)))
        with reserve_port() as port:
            core = Core(directory, port.getsockname()[1])
        stack.callback(core.stop)
        core.start()
        yield core
