#!/usr/bin/env python3
"""MCP stdio server compatibility shim for checkout / ``uv run``.

The packaged entrypoint lives in :mod:`macchiato_bot_cli.mcp` (`macchiato-mcp`).
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from macchiato_bot_cli.mcp import main  # noqa: E402

if __name__ == "__main__":
    main()
