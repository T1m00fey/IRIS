"""Opt-in single-worker Core entry point with private Prometheus metrics."""

import argparse
from pathlib import Path

from prometheus_client import CollectorRegistry, start_http_server

from .events import CallCorrelation, Component, Event, Result, configure_logging, emit
from .http import HttpMetrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=19680)
    parser.add_argument("--metrics-port", type=int, default=19701)
    parser.add_argument("--correlation-key-file", type=Path)
    args = parser.parse_args()
    configure_logging(Component.CORE)

    import uvicorn
    from app.main import app

    correlation = None
    if args.correlation_key_file:
        correlation = CallCorrelation(args.correlation_key_file.read_bytes())
    registry = CollectorRegistry()
    server, thread = start_http_server(args.metrics_port, addr="127.0.0.1", registry=registry)
    try:
        uvicorn.run(HttpMetrics(app, registry, correlation), host="127.0.0.1", port=args.port,
                    workers=1, access_log=False, log_config=None, server_header=False)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        emit(Event.RUNTIME, Result.FAILED)
        raise SystemExit(1) from None
