#!/usr/bin/env python3
"""Deploy a verified IRIS release on a Linux Docker host."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing, suppress
from pathlib import Path

SERVICES = ("backend", "frontend", "voice")
RELEASE_FILES = ("revision", "compose.yaml", "image-ids", "images.tar.gz")
TRANSFER_FILES = (*RELEASE_FILES, "SHA256SUMS")
DATABASES = ("core/core.sqlite3", "voice/voice.sqlite3")


def run(*args, capture=False, env=None):
    return subprocess.run(args, check=True, text=True, capture_output=capture, env=env).stdout


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_state(root, state):
    temporary = root / "state.tmp"
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(state, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(root / "state.json")
    directory = os.open(root, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def bundle_info(bundle):
    checksums = {}
    for line in (bundle / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        checksums[name] = digest
    if set(checksums) != set(RELEASE_FILES):
        raise ValueError("Bad release checksum manifest")
    for name, checksum in checksums.items():
        with (bundle / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise ValueError(f"Checksum mismatch: {name}")
    revision = (bundle / "revision").read_text().strip()
    ids = (bundle / "image-ids").read_text().splitlines()
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or len(ids) != len(SERVICES):
        raise ValueError("Bad release metadata")
    check_image_ids(ids)
    return revision, ids


def receive_bundle(bundle, stream):
    remaining = set(TRANSFER_FILES)
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for entry in archive:
            if entry.name not in remaining or not entry.isfile():
                raise ValueError("Unexpected file in release transfer")
            with archive.extractfile(entry) as source, (bundle / entry.name).open("xb") as target:
                shutil.copyfileobj(source, target)
            remaining.remove(entry.name)
    if remaining:
        raise ValueError("Incomplete release transfer")


def deploy_bundle(root, state, bundle, config):
    for database in DATABASES:
        if not (root / "data" / database).parent.is_dir():
            raise ValueError("Prepare data/core and data/voice before deploying")
    release = install_release(root, bundle)
    version = stage_configuration(root, release, config)
    switch(root, state, version)


def receive_release(root, state, config):
    command = re.fullmatch(r"iris-deploy ([a-f0-9]{40})", os.getenv("SSH_ORIGINAL_COMMAND", ""))
    if command is None:
        raise ValueError("Expected the SSH command iris-deploy with a commit SHA")
    if not state["current"]:
        raise ValueError("Initialize the production stack before enabling automatic deployments")
    with tempfile.TemporaryDirectory(dir=root) as directory:
        bundle = Path(directory)
        receive_bundle(bundle, sys.stdin.buffer)
        revision, _ = bundle_info(bundle)
        if revision != command[1]:
            raise ValueError("Transferred release does not match the requested commit")
        if state["current"]["revision"] == revision:
            print(f"Active release: {revision}", flush=True)
            return
        deploy_bundle(root, state, bundle, config)


def check_image_ids(ids):
    if any(not re.fullmatch(r"sha256:[a-f0-9]{64}", image) for image in ids):
        raise ValueError("Bad image ID")


def inspect_images(revision):
    tags = [f"iris-{service}:{revision}" for service in SERVICES]
    return run("docker", "image", "inspect", "--format", "{{.Id}}", *tags, capture=True).splitlines()


def install_release(root, bundle):
    revision, ids = bundle_info(bundle)
    releases = root / "releases"
    releases.mkdir(exist_ok=True)
    release = releases / revision
    if release.exists() and (release / "SHA256SUMS").read_bytes() != (bundle / "SHA256SUMS").read_bytes():
        raise ValueError(f"A different bundle is already installed for {revision}")
    with tempfile.TemporaryDirectory(dir=releases) as directory:
        staged = Path(directory) / revision
        staged.mkdir()
        for name in TRANSFER_FILES:
            shutil.copyfile(bundle / name, staged / name)
        bundle_info(staged)
        run("docker", "image", "load", "--input", str(staged / "images.tar.gz"))
        if inspect_images(revision) != ids:
            raise ValueError("Loaded image IDs differ from the release manifest")
        if not release.exists():
            staged.rename(release)
    return release


def read_env(path):
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.lstrip().startswith("#"):
            continue
        name, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name) or name in result:
            raise ValueError(f"Invalid or duplicate variable in {path.name}")
        result[name] = value
    return result


def stage_configuration(root, release, source):
    stack = read_json(source / "stack.json")
    if not isinstance(stack, dict) or set(stack) != {"project", "voice", "core_port", "web_port", "voice_port"}:
        raise ValueError("Invalid stack.json keys")
    project = stack.get("project")
    if not isinstance(project, str) or not re.fullmatch(r"iris-[a-z0-9][a-z0-9-]*", project):
        raise ValueError("stack.json requires an iris- project name")
    if type(stack.get("voice")) is not bool:
        raise ValueError("stack.json requires a boolean voice setting")
    ports = [stack.get(name) for name in ("core_port", "web_port", "voice_port")]
    if any(type(port) is not int or not 1024 <= port <= 65535 for port in ports) or len(set(ports)) != 3:
        raise ValueError("stack.json requires three distinct ports in 1024–65535")
    backend = read_env(source / "backend.env")
    if stack["voice"]:
        voice = read_env(source / "voice.env")
        for key in ("IRIS_ARI_USERNAME", "IRIS_ARI_PASSWORD", "YC_API_KEY", "YC_FOLDER_ID", "YC_PROMPT_ID", "IRIS_VOICE_TOKEN"):
            if not voice.get(key):
                raise ValueError(f"Voice requires {key}")
        if backend.get("IRIS_VOICE_TOKEN") != voice["IRIS_VOICE_TOKEN"]:
            raise ValueError("Backend and Voice service tokens differ")
        if backend.get("IRIS_CONTACT_CENTER", "1") != "1":
            raise ValueError("Voice requires IRIS_CONTACT_CENTER=1")
    configs = root / "configs"
    configs.mkdir(exist_ok=True)
    snapshot = Path(tempfile.mkdtemp(dir=configs))
    for name in ("stack.json", "backend.env", "voice.env"):
        if name != "voice.env" or stack["voice"]:
            shutil.copyfile(source / name, snapshot / name)
    public = snapshot / "voice-files"
    public.mkdir()
    public.chmod(0o755)
    if stack["voice"]:
        for key in ("IRIS_CATALOG_PATH", "IRIS_COVERAGE_PATH"):
            if path := voice.get(key):
                if not re.fullmatch(r"/config/[a-zA-Z0-9_.-]+[.]json", path):
                    raise ValueError(f"{key} must point to a JSON file under /config")
                filename = Path(path).name
                shutil.copyfile(source / filename, public / filename)
                (public / filename).chmod(0o644)
    else:
        (snapshot / "voice.env").touch()
    return {"revision": release.name, "config": snapshot.name, **stack}


def compose(root, version, *args):
    release = root / "releases" / version["revision"]
    env = {key: value for key, value in os.environ.items() if not key.startswith(("IRIS_", "COMPOSE_"))}
    env.update(
        IRIS_REVISION=version["revision"],
        IRIS_CONFIG_DIR=str(root / "configs" / version["config"]),
        IRIS_DATA_DIR=str(root / "data"),
        IRIS_CORE_PORT=str(version["core_port"]),
        IRIS_WEB_PORT=str(version["web_port"]),
        IRIS_VOICE_PORT=str(version["voice_port"]),
        IRIS_AUDIO_UPSTREAM=f"ws://127.0.0.1:{version['voice_port']}" if version["voice"] else "",
    )
    profile = ("--profile", "voice") if version["voice"] else ()
    run("docker", "compose", "--env-file", "/dev/null", "-p", version["project"],
        "-f", str(release / "compose.yaml"), *profile, *args, env=env)


def ensure_images(root, version):
    release = root / "releases" / version["revision"]
    ids = (release / "image-ids").read_text().splitlines()
    try:
        if inspect_images(version["revision"]) == ids:
            return
    except subprocess.CalledProcessError:
        pass
    revision, verified_ids = bundle_info(release)
    if revision != version["revision"]:
        raise ValueError("Installed release revision differs from deployment state")
    run("docker", "image", "load", "--input", str(release / "images.tar.gz"))
    if inspect_images(revision) != verified_ids:
        raise ValueError("Loaded image IDs differ from the release manifest")


def start(root, version):
    ensure_images(root, version)
    try:
        compose(root, version, "up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "90")
    except subprocess.CalledProcessError:
        with suppress(subprocess.CalledProcessError):
            compose(root, version, "logs", "--no-color", "--tail", "60")
        raise


def backup(root):
    backups = root / "backups"
    backups.mkdir(exist_ok=True)
    snapshot = Path(tempfile.mkdtemp(dir=backups, prefix="sqlite-"))
    for name in DATABASES:
        source = root / "data" / name
        if source.exists():
            target = snapshot / name
            target.parent.mkdir()
            with (
                closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as database,
                closing(sqlite3.connect(target)) as copy,
            ):
                database.backup(copy)
                if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError(f"SQLite backup check failed for {name}")
    print(f"Database backup: {snapshot}", flush=True)


def recover(root, state):
    print("Stopping the incomplete release", flush=True)
    compose(root, state["pending"], "down")
    if state["current"]:
        start(root, state["current"])
        print(f"Restored {state['current']['revision']}", flush=True)
    state.pop("pending")
    write_state(root, state)


def check_ports(version):
    names = ["core_port", "web_port"]
    if version["voice"]:
        names.append("voice_port")
    for name in names:
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", version[name]))


def switch(root, state, version):
    current = state["current"]
    if current and current["project"] != version["project"]:
        raise ValueError("The Compose project name is fixed for an initialized deployment")
    ensure_images(root, version)
    if current and current["revision"] != version["revision"]:
        ensure_images(root, current)
    compose(root, version, "config", "--quiet")
    state["pending"] = version
    write_state(root, state)
    try:
        if current:
            compose(root, current, "down")
        check_ports(version)
        backup(root)
        start(root, version)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError, KeyboardInterrupt):
        recover(root, state)
        raise
    write_state(root, {"current": version, "previous": current})
    print(f"Active release: {version['revision']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    deploy = actions.add_parser("deploy")
    deploy.add_argument("bundle", type=Path)
    deploy.add_argument("--config", type=Path, required=True)
    receive = actions.add_parser("receive")
    receive.add_argument("--config", type=Path, required=True)
    for name in ("rollback", "recover", "status"):
        actions.add_parser(name)
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root.resolve(strict=True)
    with (root / "deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state_path = root / "state.json"
        state = read_json(state_path) if state_path.exists() else {"current": None, "previous": None}
        if args.action == "status":
            print(json.dumps(state, indent=2))
        elif args.action == "recover":
            if "pending" in state:
                recover(root, state)
        elif "pending" in state:
            raise ValueError("Run recover before another update")
        elif args.action == "rollback":
            if not state["previous"]:
                raise ValueError("No previous release")
            switch(root, state, state["previous"])
        elif args.action == "receive":
            receive_release(root, state, args.config)
        else:
            deploy_bundle(root, state, args.bundle, args.config)


def interrupted(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError, tarfile.TarError, KeyboardInterrupt) as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
