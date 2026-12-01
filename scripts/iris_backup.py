#!/usr/bin/env python3
"""Create, verify, restore and rotate encrypted IRIS SQLite backups."""

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import zlib
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from uuid import uuid4


STAMP = "%Y%m%dT%H%M%S%fZ"
ARCHIVE = re.compile(r"(iris-(\d{8}T\d{12}Z)-[a-f0-9]{12})\.tar\.gz\.age", re.ASCII)
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?")
RECIPIENT = re.compile(r"age1[0-9a-z]{58}")
SHA256 = re.compile(r"[a-f0-9]{64}")
REVISION = re.compile(r"[a-f0-9]{40}")
MANIFEST_LIMIT = 1024 * 1024
DATABASES = {
    "core.sqlite3": {"customers", "calls", "tickets"},
    "voice.sqlite3": {"customers", "customer_services", "account_balances", "support_tickets"},
}


class BackupError(Exception):
    pass


def now():
    return datetime.now(timezone.utc)


def parse_archive_name(name):
    match = ARCHIVE.fullmatch(name)
    if not match:
        raise ValueError("invalid snapshot name")
    return match[1], datetime.strptime(match[2], STAMP).replace(tzinfo=timezone.utc)


def valid_alias(alias):
    return bool(ALIAS.fullmatch(alias) and not alias.endswith(".") and not RESERVED.fullmatch(alias))


def sync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def operation_lock(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError as error:
        raise BackupError(f"Operation in progress or stale lock: {path}") from error
    try:
        yield
    finally:
        path.rmdir()


def regular_file(path):
    if not stat.S_ISREG(path.stat().st_mode):
        raise BackupError(f"Expected a regular file: {path}")
    return path


def copy_file(source, target):
    with source.open("rb") as reader, target.open("xb") as writer:
        before = os.fstat(reader.fileno())
        shutil.copyfileobj(reader, writer)
        with source.open("rb") as current:
            after = os.fstat(current.fileno())
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if any(getattr(before, field) != getattr(after, field) for field in fields) or writer.tell() != before.st_size:
            raise BackupError(f"File changed during backup: {source}")


def sqlite_readonly(path):
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)


def snapshot_db(source, target, timeout):
    deadline = monotonic() + timeout

    def check_deadline(_status, _remaining, _total):
        if monotonic() > deadline:
            raise BackupError(f"SQLite backup timed out for {target.name}")

    with closing(sqlite_readonly(source)) as reader, closing(sqlite3.connect(target)) as writer:
        # Keep a fixed recovery point while the source continues accepting WAL commits.
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
        reader.backup(writer, pages=256, progress=check_deadline, sleep=0.1)
        if writer.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise BackupError(f"Cannot produce a standalone SQLite file: {target.name}")
    verify_db(target)


def verify_db(path):
    with closing(sqlite_readonly(path)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode").fetchone() == ("wal",):
            raise BackupError(f"Expected a standalone SQLite file: {path.name}")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not DATABASES[path.name] <= tables:
            raise BackupError(f"Missing expected IRIS tables in {path.name}")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError(f"SQLite integrity_check failed in {path.name}")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError(f"SQLite foreign_key_check failed in {path.name}")


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run_age(executable, args, source, target):
    with source.open("rb") as reader, target.open("xb") as writer:
        result = subprocess.run([executable, *args], stdin=reader, stdout=writer, check=False)
        if result.returncode != 0:
            raise BackupError(f"age exited with status {result.returncode}")
        writer.flush()
        os.fsync(writer.fileno())


def backup(args):
    databases = {"core.sqlite3": regular_file(args.core_db), "voice.sqlite3": regular_file(args.voice_db)}
    if args.core_db.samefile(args.voice_db):
        raise BackupError("Core and Voice must point to separate SQLite files")
    if any(not RECIPIENT.fullmatch(recipient) for recipient in args.recipient):
        raise BackupError("Supply native age X25519 public recipients (age1…)")

    files = {}
    for specification in args.file:
        alias, separator, path = specification.partition("=")
        if not separator or not path or not valid_alias(alias) or alias in files:
            raise BackupError("Each --file must use a unique portable NAME=PATH")
        source = regular_file(Path(path))
        if source.resolve().name.endswith(("-wal", "-shm", "-journal")) or any(
            source.samefile(db) for db in databases.values()
        ):
            raise BackupError("SQLite files and sidecars cannot be included as ordinary files")
        files[alias] = source

    store = args.store.resolve()
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    with operation_lock(store / ".iris-backup.lock"), tempfile.TemporaryDirectory(
        prefix=".iris-backup-", dir=args.scratch
    ) as directory:
        stage = Path(directory)
        started = now()
        snapshot = f"iris-{started.strftime(STAMP)}-{uuid4().hex[:12]}"
        paths = {}
        for name, source in databases.items():
            paths[name] = stage / name
            snapshot_db(source, paths[name], args.sqlite_timeout)
        for alias, source in files.items():
            name = f"files/{alias}"
            paths[name] = stage / f"file-{alias}"
            copy_file(source, paths[name])
        manifest = {
            "version": 1,
            "snapshot": snapshot,
            "revision": args.revision,
            "started_at": started.isoformat(),
            "captured_at": now().isoformat(),
            "entries": {name: {"bytes": path.stat().st_size, "sha256": file_sha256(path)}
                        for name, path in paths.items()},
        }
        metadata = stage / "manifest.json"
        metadata.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if metadata.stat().st_size > MANIFEST_LIMIT:
            raise BackupError("Manifest exceeds the size limit")
        plaintext = stage / "snapshot.tar.gz"
        with tarfile.open(plaintext, "w:gz", compresslevel=3) as archive:
            archive.add(metadata, arcname="manifest.json")
            for name, path in paths.items():
                archive.add(path, arcname=name)
        with tempfile.TemporaryDirectory(prefix=".iris-encrypt-", dir=store) as delivery:
            encrypted = Path(delivery) / "snapshot.age"
            recipients = [value for recipient in args.recipient for value in ("--recipient", recipient)]
            run_age(args.age, ["--encrypt", *recipients], plaintext, encrypted)
            final = store / f"{snapshot}.tar.gz.age"
            if os.path.lexists(final):
                raise BackupError(f"Snapshot already exists: {final}")
            encrypted.rename(final)
            sync_dir(store)
    print(final)


def read_manifest(archive):
    member = archive.next()
    if not member or member.name != "manifest.json" or not member.isfile() or member.size > MANIFEST_LIMIT:
        raise BackupError("Expected a regular manifest.json as the first archive entry")
    with archive.extractfile(member) as stream:
        data = json.load(stream)
    try:
        entries = data["entries"]
        _, started = parse_archive_name(data["snapshot"] + ".tar.gz.age")
        captured = datetime.fromisoformat(data["captured_at"])
        if (data["version"] != 1 or not REVISION.fullmatch(data["revision"])
                or datetime.fromisoformat(data["started_at"]) != started or captured < started
                or not DATABASES.keys() <= entries.keys() or len(entries) <= len(DATABASES)):
            raise ValueError
        for name, entry in entries.items():
            if name not in DATABASES and not (name.startswith("files/") and valid_alias(name[6:])):
                raise ValueError
            if type(entry["bytes"]) is not int or entry["bytes"] < 0 or not SHA256.fullmatch(entry["sha256"]):
                raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise BackupError("Invalid backup manifest") from error
    return data


def unpack(args, encrypted, directory, target):
    expected_snapshot, _ = parse_archive_name(encrypted.name)
    plaintext = directory / "snapshot.tar.gz"
    identities = [value for identity in args.identity for value in ("--identity", str(identity.resolve()))]
    # Finish authenticated decryption before processing any archive member.
    run_age(args.age, ["--decrypt", *identities], regular_file(encrypted), plaintext)
    target.mkdir(mode=0o700)
    (target / "files").mkdir(mode=0o700)
    with gzip.open(plaintext, "rb") as compressed, tarfile.open(fileobj=compressed, mode="r|") as archive:
        manifest = read_manifest(archive)
        if manifest["snapshot"] != expected_snapshot:
            raise BackupError(f"Snapshot name does not match its manifest: {encrypted.name}")
        pending = dict(manifest["entries"])
        while (member := archive.next()) is not None:
            expected = pending.pop(member.name, None)
            if expected is None or member.type != tarfile.REGTYPE or member.size != expected["bytes"]:
                raise BackupError("Unexpected archive entry, type or size")
            path = target / member.name
            with archive.extractfile(member) as reader, path.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
            if path.stat().st_size != expected["bytes"] or file_sha256(path) != expected["sha256"]:
                raise BackupError(f"Checksum or size mismatch for {member.name}")
        if pending:
            raise BackupError("Archive is missing entries listed in the manifest")
        # Finish reading gzip so its trailer is checked even after tar's end marker.
        while compressed.read(1024 * 1024):
            pass
    for name in DATABASES:
        verify_db(target / name)
    with (target / "manifest.json").open("x", encoding="utf-8") as writer:
        json.dump(manifest, writer, indent=2)
        writer.write("\n")
        writer.flush()
        os.fsync(writer.fileno())
    return manifest


def verify(args):
    with tempfile.TemporaryDirectory(prefix=".iris-verify-", dir=args.scratch) as directory:
        stage = Path(directory)
        manifest = unpack(args, args.archive, stage, stage / "fileset")
        print(json.dumps(manifest, indent=2))


def restore(args):
    parent = args.target.parent.resolve(strict=True)
    target = parent / args.target.name
    with operation_lock(parent / f".{target.name}.iris-restore.lock"):
        if os.path.lexists(target):
            raise BackupError(f"Restore target must not exist: {target}")
        with tempfile.TemporaryDirectory(prefix=".iris-restore-", dir=parent) as directory:
            stage = Path(directory)
            staged_target = stage / "fileset"
            unpack(args, args.archive, stage, staged_target)
            for folder in (staged_target / "files", staged_target):
                sync_dir(folder)
            if os.path.lexists(target):
                raise BackupError(f"Restore target already exists: {target}")
            staged_target.rename(target)
            sync_dir(parent)
    print(target)


def prune(args):
    store = args.store.resolve(strict=True)
    with operation_lock(store / ".iris-backup.lock"):
        snapshots = []
        current = now()
        cutoff = current - timedelta(days=args.keep_days)
        for path in store.iterdir():
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            try:
                _, stamp = parse_archive_name(path.name)
            except ValueError:
                continue
            if stamp <= current:
                snapshots.append((stamp, path))
        snapshots.sort(reverse=True)
        candidates = [path for stamp, path in snapshots[args.keep_last:] if stamp < cutoff]
        if not args.apply:
            for path in candidates:
                print(f"Would delete {path}")
            return
        if candidates:
            for _, path in snapshots[:args.keep_last]:
                with tempfile.TemporaryDirectory(prefix=".iris-prune-", dir=args.scratch) as directory:
                    stage = Path(directory)
                    unpack(args, path, stage, stage / "fileset")
        for path in candidates:
            path.unlink()
            print(f"Deleted {path}")
        if candidates:
            sync_dir(store)


def integer_at_least(minimum):
    def parse(value):
        number = int(value)
        if number < minimum:
            raise argparse.ArgumentTypeError(f"expected an integer >= {minimum}")
        return number

    return parse


def main():
    if os.name == "posix":
        os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--age", default="age", help="path to the age executable")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("backup", help="create and encrypt a snapshot")
    create.add_argument("--store", type=Path, required=True)
    for option, variable in (("--core-db", "DATABASE_PATH"), ("--voice-db", "IRIS_DB_PATH")):
        path = os.getenv(variable) or None
        create.add_argument(option, type=Path, default=path, required=path is None, help=f"defaults to {variable}")
    create.add_argument("--file", action="append", required=True, metavar="NAME=PATH")
    create.add_argument("--recipient", action="append", required=True, metavar="AGE_PUBLIC_KEY")
    create.add_argument("--revision", required=True, help="40-character Git commit of the running IRIS code")
    create.add_argument("--sqlite-timeout", type=integer_at_least(1), default=60, metavar="SECONDS")
    create.set_defaults(run=backup)

    check = commands.add_parser("verify", help="decrypt and validate a snapshot without publishing files")
    recover = commands.add_parser("restore", help="validate and publish a snapshot to a new directory")
    rotate = commands.add_parser("prune", help="preview or apply retention in one backup repository")
    for command in (check, recover, rotate):
        command.add_argument("--identity", type=Path, action="append", default=[], required=command is not rotate)
    for command in (check, recover):
        command.add_argument("--archive", type=Path, required=True)
    for command in (create, check, rotate):
        command.add_argument("--scratch", type=Path, required=True, help="existing private temporary workspace")
    check.set_defaults(run=verify)
    recover.add_argument("--target", type=Path, required=True, help="new directory under an existing private parent")
    recover.set_defaults(run=restore)
    rotate.add_argument("--store", type=Path, required=True)
    rotate.add_argument("--keep-last", type=integer_at_least(1), default=3)
    rotate.add_argument("--keep-days", type=integer_at_least(0), default=7)
    rotate.add_argument("--apply", action="store_true", help="verify retained copies and delete expired archives")
    rotate.set_defaults(run=prune)

    args = parser.parse_args()
    if args.command == "backup" and not REVISION.fullmatch(args.revision):
        parser.error("--revision must be a full lowercase Git commit hash")
    if args.command == "prune" and args.apply and not args.identity:
        parser.error("prune --apply requires --identity")
    try:
        args.run(args)
    except (BackupError, OSError, sqlite3.Error, tarfile.TarError, ValueError, EOFError, zlib.error) as error:
        parser.exit(1, f"IRIS backup: {error}\n")


if __name__ == "__main__":
    main()
