# Contributing to macchiatoBot

Thank you for your interest in contributing to **macchiatoBot**!

## Development Setup

Requirements: **Python >= 3.11** and **[uv](https://docs.astral.sh/uv/)**.

```bash
git clone https://github.com/Osc-7/macchiatoBot.git
cd macchiatoBot
uv sync --all-groups --all-extras
```

Generate a local starter config if you want to run the daemon manually:

```bash
uv run macchiato init
uv run macchiato doctor
```

Unit tests do **not** require live API keys or external services:

```bash
uv run pytest tests/test_config.py tests/test_setup_cli.py tests/test_cli.py -v --tb=short
```

## Repository Layer Boundaries

Please place new code in the layer that owns the responsibility (see [docs/architecture.md](docs/architecture.md) for the full design):

| Layer | Path | Owns |
|---|---|---|
| Frontend adapters | `src/frontend/*` | Channel parsing, formatting, callbacks (no agent state or direct tool execution) |
| Packaged CLI & daemon | `src/macchiato_bot_cli/` | Entrypoints (`macchiato`, `macchiato-daemon`, `macchiato-feishu`, `macchiato-mcp`) |
| Automation & IPC | `src/system/automation/` | IPC server/client, task queue, scheduler, Auth/Principal, `AgentEndpoint`, `ThreadCoordinator` |
| Kernel | `src/system/kernel/` | `AgentKernel`, `CorePool`, `KernelScheduler`, tool execution & permissions, context compression |
| Agent core | `src/agent_core/` | Agent loop, prompts, LLM providers, memory, Thread store, core tools, remote routing |
| App tools | `src/system/tools/` | User-facing tools and registry assembly |
| Remote worker | `src/macchiato_remote/` | Lightweight worker package (`packages/macchiato-remote`) |
| DSH web bridge | `integrations/dsh-harness/` | Optional DeepSeek Harness web UI plugin pair |

## Code Quality & Style

- Format Python changes with `black` (line length 88) and `isort` (`profile = "black"`):
  ```bash
  uv run black --check src/ tests/
  uv run isort --check-only src/ tests/
  ```
- Keep configuration schemas strict (`extra="forbid"`). Whenever you add or change a config field in `src/agent_core/config/`, update `config/config.full.example.yaml` and run `uv run pytest tests/test_config.py`.
- Avoid dead compatibility shims—update call sites directly and keep PRs focused.
- Never commit secrets, personal domains/IPs, `config/config.yaml`, `.env`, `src/agent_core/prompts/system/user.md`, or runtime `data/` / `logs/` artifacts.

## Pull Request Checklist

1. Run unit tests covering every modified area.
2. Add tests for new features or bug fixes.
3. Update relevant documentation (`README.md` / `README_zh.md` / `docs/`).
4. Verify package build if you touched `pyproject.toml`, `packages/`, or bundled assets (clean stale `build/` first so deleted modules are never re-packaged):
   ```bash
   rm -rf build dist packages/macchiato-remote/build
   uv build --wheel -o dist/
   uv build --wheel -o dist/ packages/macchiato-remote
   ```
5. Keep release commits (version bumps and tags) separate from feature/fix PRs. See [deploy/RELEASING.md](deploy/RELEASING.md).
