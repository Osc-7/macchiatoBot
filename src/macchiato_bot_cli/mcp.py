#!/usr/bin/env python3
"""Packaged MCP stdio server entrypoint (`macchiato-mcp`)."""

from __future__ import annotations

import asyncio

from agent_core.config import get_config
from frontend.mcp_server import run_stdio_server


def main() -> None:
    config = get_config()
    asyncio.run(run_stdio_server(config=config))


if __name__ == "__main__":
    main()
