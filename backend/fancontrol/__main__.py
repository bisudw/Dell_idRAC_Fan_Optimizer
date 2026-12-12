"""Entry: python -m fancontrol --config path"""

from __future__ import annotations

import argparse
import logging

import uvicorn

from fancontrol.api.app import create_app, create_backend
from fancontrol.config import load_config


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