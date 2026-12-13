"""Entry point: `python -m backend.main [--mode mock|live] [--port N] [--host H]`."""

from __future__ import annotations

import argparse
import logging

import uvicorn

from backend.api.app import create_app
from backend.core.config import load_secrets, load_settings
from backend.core.logging_setup import setup_logging


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="BTC Edge Engine (decision support / paper trading only)")
    ap.add_argument("--mode", choices=["mock", "live"], help="data mode (default: config/settings.yaml app.data_mode)")
    ap.add_argument("--port", type=int, help="HTTP port (default 8000)")
    ap.add_argument("--host", help="bind address (default 127.0.0.1)")
    ap.add_argument("--config", help="path to a settings YAML file")
    args = ap.parse_args(argv)

    settings = load_settings(args.config)
    over: dict = {}
    if args.mode:
        over.setdefault("app", {})["data_mode"] = args.mode
    if args.port:
        over.setdefault("app", {})["port"] = args.port
    if args.host:
        over.setdefault("app", {})["host"] = args.host
    if over:
        settings = settings.merged(over)
    setup_logging(settings.app.log_level, settings.app.log_json)
    log = logging.getLogger("backend.main")
    log.info("BTC Edge Engine: mode=%s http://%s:%d  (paper trading / decision support only; no real orders)",
             settings.app.data_mode, settings.app.host, settings.app.port)
    app = create_app(settings, load_secrets())
    uvicorn.run(app, host=settings.app.host, port=settings.app.port, log_level="warning", ws_ping_interval=20)


if __name__ == "__main__":
    main()
