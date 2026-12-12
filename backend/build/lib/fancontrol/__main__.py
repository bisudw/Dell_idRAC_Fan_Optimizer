"""Entry: python -m fancontrol --config path"""

from __future__ import annotations

import argparse
import logging
import os
import socket

import uvicorn

from fancontrol.api.app import create_app, create_backend
from fancontrol.config import load_config


def _port_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        if os.name != "nt":
            # Like uvicorn: ignore TIME_WAIT leftovers from a restart. Linux still
            # refuses a port another socket is listening on.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Dell R720 fan controller")
    parser.add_argument("--config", required=True, help="Path to config TOML")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config(args.config)
    # Fail before touching the fans: an instance that takes control and then dies on
    # "port in use" would hand the fans to iDRAC behind the running instance's back.
    if not _port_free(cfg.server.host, cfg.server.port):
        raise SystemExit(f"port {cfg.server.port} already in use: another fancontrol running? not starting")
    engine, _, _, hw = create_backend(cfg)
    app = create_app(config=cfg, prebuilt_engine=engine)
    try:
        uvicorn.run(
            app,
            host=cfg.server.host,
            port=cfg.server.port,
            log_level=args.log_level.lower(),
        )
    finally:
        # Last-resort if lifespan shutdown did not run (hard kill still uses atexit on Engine).
        if not engine._auto_restored:
            hw.restore_auto_sync()


if __name__ == "__main__":
    main()