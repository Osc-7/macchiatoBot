#!/usr/bin/env python3
"""Packaged Feishu WebSocket gateway entrypoint (`macchiato-feishu`)."""

from __future__ import annotations

import logging
import sys


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )
    logging.getLogger("frontend.feishu").setLevel(logging.INFO)
    logger = logging.getLogger("feishu_ws_gateway")

    try:
        from frontend.feishu.ws_client import run_ws_client
    except ImportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        run_ws_client()
    except KeyboardInterrupt:
        logger.info("Feishu ws gateway stopped by user (KeyboardInterrupt)")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Feishu ws gateway exited with error: %s", exc)
        raise


if __name__ == "__main__":
    main()
