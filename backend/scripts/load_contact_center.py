"""Measure Contact Center over loopback HTTP in a fresh synthetic SQLite per run."""

import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
import json
from math import ceil
import os
from pathlib import Path
from socket import socket
import sqlite3
import subprocess
import sys
from time import perf_counter

import httpx
import psutil


CATEGORIES = ("SALES", "L1", "L2")
OPERATORS = 12
VOICE = "/api/v1/voice"
OPERATOR = "/api/v1/contact-center"
VOICE_TOKEN = "synthetic-voice"
ROOT = Path(__file__).resolve().parents[2]
SERVER = """
import sys
from threading import Thread
from uvicorn import Config, Server

server = Server(Config('app.main:app', host='127.0.0.1', port=int(sys.argv[1]), access_log=False))
def stop_on_eof():
    sys.stdin.read()
    server.should_exit = True
Thread(target=stop_on_eof, daemon=True).start()
server.run()
"""


def token(employee_id):
    return f"synthetic-{employee_id}"


def seed(path):
    with closing(sqlite3.connect(path)) as db, db:
        for index in range(OPERATORS):
            employee = f"load-{index:02d}"
            since = f"2020-01-01 00:00:{index:02d}"
            skill = CATEGORIES[index % len(CATEGORIES)]
            db.execute(
                "INSERT INTO employees (id, full_name, department, status, updated_at, is_current) VALUES (?,?,?,?,?,0)",
                (employee, employee, "technical_support", "available", since),
            )
            db.execute(
                "INSERT INTO cc_workforce (employee_id, role, skills, on_shift, available_since, "
                "notifications_enabled, sound_enabled) VALUES (?, 'operator', ?, 1, ?, 1, 1)",
                (employee, json.dumps([skill]), since),
            )


def query(path, sql):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


def summary(latencies):
    ordered = sorted(latencies)
    return {"requests": len(ordered), **{
        name: round(ordered[ceil(len(ordered) * fraction) - 1] * 1000, 2)
        for name, fraction in (("p50_ms", .50), ("p95_ms", .95), ("p99_ms", .99), ("max_ms", 1))
    }}


def processes(process):
    return [process, *process.children(recursive=True)]


async def sample(process, path, peaks):
    while True:
        server = processes(process)
        values = {
            "rss_bytes": sum(item.memory_info().rss for item in server),
            "threads": sum(item.num_threads() for item in server),
            "wal_bytes": path.with_name(path.name + "-wal").stat().st_size,
            "db_bytes": path.stat().st_size,
        }
        for key, value in values.items():
            peaks[key] = max(peaks[key], value)
        await asyncio.sleep(0.025)


def cpu_seconds(process):
    return sum(times.user + times.system for times in (item.cpu_times() for item in processes(process)))


async def exercise(client, database, concurrency):
    latencies = defaultdict(list)
    statuses = defaultdict(Counter)
    errors = Counter()
    lifecycle = []

    async def request(stage, path, *, method="POST", payload=None, auth=VOICE_TOKEN):
        start = perf_counter()
        try:
            response = await client.request(method, path, json=payload, headers={"Authorization": f"Bearer {auth}"})
            statuses[stage][str(response.status_code)] += 1
            if response.status_code == 200:
                return response.json()
            errors[f"{stage}: HTTP {response.status_code}"] += 1
        except (httpx.HTTPError, ValueError) as error:
            errors[f"{stage}: {type(error).__name__}"] += 1
        finally:
            latencies[stage].append(perf_counter() - start)
        return None

    async def inbound(index):
        start = perf_counter()
        call = await request("register", VOICE + "/calls", payload={"provider_call_id": f"load/{index}"})
        if call is None:
            return None
        path = f"{VOICE}/calls/{call['id']}"
        if not await request("ai_connected", path + "/connected"):
            return None
        return start, path, CATEGORIES[index % 3], ("normal", "low", "high")[(index // 3) % 3]

    started = perf_counter()
    incoming = [call for call in await asyncio.gather(*(inbound(index) for index in range(concurrency))) if call]
    before_handoff = perf_counter()
    await asyncio.gather(*(
        request("handoff", path + "/handoff", payload={"event_id": "handoff", "category": category, "priority": priority})
        for _, path, category, priority in incoming
    ), *(
        request("workspace", OPERATOR + "/workspace", method="GET", auth=token(f"load-{index:02d}"))
        for index in range(OPERATORS)
    ))
    handoff_wall = perf_counter() - before_handoff
    start_by_call = {path.rsplit("/", 1)[-1]: start for start, path, _, _ in incoming}

    async def complete(assignment_id, call_id, employee_id):
        path = f"{VOICE}/calls/{call_id}"
        if not await request("accept", f"{OPERATOR}/assignments/{assignment_id}/accept", auth=token(employee_id)):
            return False
        if not await request("operator_connected", f"{path}/assignments/{assignment_id}/connected"):
            return False
        if not await request("finish", path + "/finish", payload={"status": "completed", "outcome": "unknown"}):
            return False
        lifecycle.append(perf_counter() - start_by_call[call_id])
        return True

    for _ in range(concurrency):
        offered = await asyncio.to_thread(query, database,
            "SELECT id, call_id, employee_id FROM cc_assignments WHERE state = 'offered' ORDER BY id")
        if not offered or not any(await asyncio.gather(*(complete(*row) for row in offered))):
            break
    elapsed = perf_counter() - started
    violations = dict(query(database, """
        SELECT 'nonterminal_calls', count(*) FROM calls WHERE status != 'completed' OR phase IS NOT NULL
        UNION ALL SELECT 'nonclosed_queue', count(*) FROM cc_live_queue WHERE state != 'closed'
        UNION ALL SELECT 'wrong_operator', count(*) FROM cc_assignments a JOIN cc_workforce w USING (employee_id)
            JOIN cc_live_queue q USING (call_id) WHERE NOT EXISTS (SELECT 1 FROM json_each(w.skills) WHERE value = q.category)
        UNION ALL SELECT 'abnormal_assignments', count(*) FROM cc_assignments WHERE state != 'ended' OR connected_at IS NULL
        UNION ALL SELECT 'duplicate_assignments', count(*) FROM
            (SELECT call_id FROM cc_assignments GROUP BY call_id HAVING count(*) != 1)
        UNION ALL SELECT 'unavailable_employees', count(*) FROM employees WHERE status != 'available'
        UNION ALL SELECT 'pending_commands', count(*) FROM cc_voice_commands WHERE acknowledged_at IS NULL AND cancelled_at IS NULL
    """))
    return {
        "concurrency": concurrency, "completed": len(lifecycle), "elapsed_s": round(elapsed, 3),
        "calls_s": round(len(lifecycle) / elapsed, 2), "requests_s": round(sum(map(len, latencies.values())) / elapsed, 2),
        "handoff_wall_s": round(handoff_wall, 3), "http": {key: summary(values) for key, values in latencies.items()},
        "lifecycle": summary(lifecycle) if lifecycle else {}, "errors": errors, "statuses": statuses,
        "violations": violations,
        "row_counts": dict(query(database, "SELECT 'calls', count(*) FROM calls UNION ALL "
                                 "SELECT 'queue', count(*) FROM cc_live_queue UNION ALL "
                                 "SELECT 'assignments', count(*) FROM cc_assignments")),
    }


async def run(source, output, concurrency, repetition):
    directory = output / f"c{concurrency}-r{repetition}"
    directory.mkdir()
    path = directory / "core.sqlite3"
    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    environment = {key: value for key, value in os.environ.items() if not key.startswith("IRIS_")}
    base_url = f"http://127.0.0.1:{port}"
    environment.update(
        PYTHONPATH=str(source / "backend"), DATABASE_PATH=str(path), IRIS_DB_PATH=str(directory / "voice.sqlite3"),
        IRIS_API_TARGET=base_url, IRIS_CORE_URL=base_url, IRIS_CONTACT_CENTER="1", IRIS_DEMO="0",
        IRIS_ASSIGNMENT_TIMEOUT_SECONDS="90", IRIS_CONNECTION_TIMEOUT_SECONDS="90", IRIS_VOICE_TOKEN=VOICE_TOKEN,
        IRIS_OPERATOR_TOKENS=json.dumps({token(f"load-{index:02d}"): f"load-{index:02d}" for index in range(OPERATORS)}),
    )
    log_path = directory / "api.log"
    with log_path.open("wb") as log:
        server = subprocess.Popen([sys.executable, "-c", SERVER, str(port)], cwd=source, env=environment,
                                  stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
    try:
        process = psutil.Process(server.pid)
        async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=20,
            limits=httpx.Limits(max_connections=concurrency + OPERATORS, max_keepalive_connections=concurrency + OPERATORS),
        ) as client:
            async with asyncio.timeout(15):
                while server.poll() is None:
                    try:
                        if (await client.get("/health", timeout=0.5)).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.05)
                else:
                    raise RuntimeError(log_path.read_text(encoding="utf-8", errors="replace"))
            seed(path)
            peaks = Counter()
            initial_cpu = cpu_seconds(process)
            sampling = asyncio.create_task(sample(process, path, peaks))
            try:
                result = await exercise(client, path, concurrency)
            finally:
                sampling.cancel()
                await asyncio.gather(sampling, return_exceptions=True)
                if not sampling.cancelled():
                    sampling.result()
            result["resources"] = dict(peaks, cpu_s=round(cpu_seconds(process) - initial_cpu, 3))
            result["repetition"] = repetition
            result["sqlite_lock_errors"] = log_path.read_text(encoding="utf-8", errors="replace").count("database is locked")
            (directory / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
            print(f"{concurrency=} {repetition=} {result['completed']=} {result['elapsed_s']=} {result['errors']=}", flush=True)
            return result
    finally:
        server.stdin.close()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            for child in psutil.Process(server.pid).children(recursive=True):
                child.kill()
            server.kill()
            server.wait(timeout=10)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True, help="New directory under the worktree's test-results")
    parser.add_argument("--levels", nargs="+", type=int, default=[10, 30, 50, 100, 200])
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output.resolve()
    test_results = ROOT / "test-results"
    if not output.is_relative_to(test_results) or output == test_results or min(*args.levels, args.repeats) < 1:
        parser.error("Use a new output directory inside test-results and positive levels and repeats")
    output.mkdir(parents=True)
    results = []
    for concurrency in args.levels:
        for repetition in range(1, args.repeats + 1):
            results.append(await run(source, output, concurrency, repetition))
    (output / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return int(any(result["errors"] or any(result["violations"].values()) or
                   result["completed"] != result["concurrency"] or
                   any(count != result["concurrency"] for count in result["row_counts"].values())
                   for result in results))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
