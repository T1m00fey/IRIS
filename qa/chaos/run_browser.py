"""Run Playwright against a fresh local Core and a QA-owned Vite proxy."""

import argparse
import subprocess
from contextlib import ExitStack
from uuid import uuid4

from stand import ARTIFACTS, ROOT, TOKEN, local_core, reserve_port, wait_for

FRONTEND = ROOT / "frontend"
VITE = """
import { preview } from 'vite'
const server = await preview({ configLoader: 'native', preview: {
  host: '127.0.0.1', port: Number(process.argv[1]), strictPort: true,
} })
process.stdin.resume()
process.stdin.once('end', () => { server.httpServer.close() })
"""


def stop(process):
    process.stdin.close()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("msedge", "chrome"))
    parser.add_argument("playwright", nargs="*", help="Playwright arguments after --")
    args = parser.parse_args()
    with ExitStack() as stack:
        core = stack.enter_context(local_core())
        subprocess.run(["node", "node_modules/vite/bin/vite.js", "build", "--configLoader", "native"],
                       cwd=FRONTEND, env=core.env, check=True)
        with reserve_port() as port:
            frontend_port = port.getsockname()[1]
        frontend_url = f"http://127.0.0.1:{frontend_port}"
        env = {**core.env, "IRIS_API_TARGET": core.url, "IRIS_E2E_URL": frontend_url, "IRIS_E2E_VOICE_TOKEN": TOKEN}
        if args.channel:
            env["IRIS_BROWSER_CHANNEL"] = args.channel
        log = ARTIFACTS / f"vite-{uuid4().hex}.log"
        with log.open("wb") as output:
            vite = subprocess.Popen(
                ["node", "--input-type=module", "-e", VITE, str(frontend_port)], cwd=FRONTEND,
                stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT, env=env,
            )
        stack.callback(stop, vite)
        wait_for(vite, frontend_url, log)
        command = [
            "node", "node_modules/@playwright/test/cli.js", "test", "--config=playwright.chaos.config.ts",
            "--output", str(ARTIFACTS / "browser"), *args.playwright,
        ]
        result = subprocess.run(command, cwd=FRONTEND, env=env, check=False)
        if vite.poll() is not None:
            raise RuntimeError(f"Vite exited with code {vite.returncode}. See {log}")
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
