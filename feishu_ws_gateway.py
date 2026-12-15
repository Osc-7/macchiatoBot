#!/usr/bin/env python3
"""Feishu WebSocket gateway compatibility shim for checkout / ``uv run``.

The packaged entrypoint lives in :mod:`macchiato_bot_cli.feishu` (`macchiato-feishu`).
"""

from macchiato_bot_cli.feishu import main

if __name__ == "__main__":
    main()
