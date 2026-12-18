# macchiatoBot

<p align="center">
  <strong>An extensible Personal Agent that stays with you everywhere and works directly on any of your machines.</strong>
</p>

<p align="center">
  <a href="https://github.com/Osc-7/macchiatoBot/actions/workflows/ci.yml"><img src="https://github.com/Osc-7/macchiatoBot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/macchiato-bot/"><img src="https://img.shields.io/pypi/v/macchiato-bot?label=macchiato-bot" alt="PyPI macchiato-bot"></a>
  <a href="https://pypi.org/project/macchiato-remote/"><img src="https://img.shields.io/pypi/v/macchiato-remote?label=macchiato-remote" alt="PyPI macchiato-remote"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg" alt="Python 3.11+">
</p>

<p align="center">
  English | <a href="README_zh.md">中文</a>
</p>

---

Most AI assistants are trapped in a chat box or an isolated toy sandbox. **macchiatoBot** is a **long-running, extensible Personal Agent** built to actually get real work done across your daily life and engineering workflows:

- **One personal agent across every device** — talk to it from Feishu/Lark on your phone, a Web UI, your terminal, or let it reach out on schedule; every channel shares the same identity, memory, and multi-thread history.
- **Flexible execution workspaces** — switch *where* tools execute per conversation (cloud server, your MacBook, a lab workstation, or a GPU box) without moving your memory, API keys, or chat history.
- **Extensible without forking** — plug in Markdown Skills, local & remote MCP servers, external coding/network agents (Zed ACP & A2A), custom models, and scheduled automations.

```text
  Where you talk                   Your Always-On Personal Agent             Where the work actually runs
 ┌───────────────────┐            ┌──────────────────────────────┐          ┌──────────────────────────────┐
 │ Feishu / Lark     │            │      macchiato-daemon        │          │ Cloud / Host Workspace       │
 │ DSH Web UI        │─── IPC ───▶│  Memory · LIVE_STATE · Goals │── route ─▶│   always-on, isolated home   │
 │ Terminal CLI      │            │  Threads · Cron · Approvals  │          ├──────────────────────────────┤
 │ MCP / Cron Wakes  │            │  Multi-Model · Subagents     │─── WS ──▶│ Your Laptop (macchiato-remote)│
 └───────────────────┘            └──────────────────────────────┘    │     │   local files, shell & MCP   │
                                                                      │     ├──────────────────────────────┤
                                                                      └───▶ │ GPU / Lab Server             │
                                                                            │   long jobs, auto wake-up    │
                                                                            └──────────────────────────────┘
```

---

## Why macchiatoBot?

### 1. Flexible Execution Workspaces — Work Where Your Files & Compute Live

Instead of uploading files into a throwaway sandbox, bind any conversation thread to the exact machine and directory you want — and switch anytime with `/remote-use`, `/cloud-use`, or the agent's `switch_workspace` tool:

- **Cloud / Server Workspace (default)**: Always-on workspace with persistent state, cron jobs, and optional Linux per-user OS isolation (`runuser`).
- **Your Laptop / Workstation**: Run a tiny worker (`macchiato-remote`) to expose only the folder you authorize — edit local repos, inspect desktop files, attach screenshots/documents, or drive local browser/app **Remote MCP** servers (e.g. local Chrome DevTools).
- **GPU Boxes & Remote Servers**: Kick off builds, experiments, or training scripts in the background. When a long bash job finishes, the daemon automatically wakes your thread and delivers results — even if you asked from your phone hours earlier.
- **Zero duplicate setup**: Memory, threads, LLM keys, and chat gateways stay on your daemon host. Remote machines only run `macchiato-remote` (4 lightweight dependencies) under scoped permission profiles (`strict`, `dev`, `host-user`, `host-admin`), with binary-stream attachment mirroring into `.macchiato/inbox/`.

### 2. Extensible Personal Agent Stack

Grow your agent's capabilities cleanly without touching core runtime code:

| Extension Layer | How It Extends Your Agent |
|---|---|
| **Skills** | Drop a `SKILL.md` into `~/.agents/skills/` or `<workspace>/.macchiato/skills/` — progressively disclosed on demand via `load_skill`. |
| **Local & Remote MCP** | Connect `stdio`, `streamable_http`, or `sse` MCP servers on the daemon **or** directly on your remote worker (`location: remote`, auto-attached on `/remote-use`). |
| **Multi-Agent (Native · ACP · A2A)** | Spawn parallel native subagents with P2P messaging, delegate coding work to local **Zed ACP** agents (e.g. Claude Code), or call remote **Linux Foundation A2A** agents. |
| **Hot-Reload Model Catalog** | Mix OpenAI-compatible, Anthropic Messages, Gemini Native, and Codex OAuth providers; switch or register new models live with `/model add` and `/model reload`. |
| **Automations, Goals & Wakes** | Define declarative cron jobs in YAML, track multi-step Goals across turns, and schedule future wake-ups (`schedule_wake`). |
| **Multi-Channel Frontends** | CLI, Feishu/Lark (streaming cards & interactive approvals), DSH Web UI (file/Office preview, workspace switcher, subagent panel), and MCP stdio server. |

### 3. Continuous Memory & Cross-Device Multi-Thread Sync

- **One Principal, Many Threads**: Start a quick side-topic from your laptop or phone without polluting your main chat; idle topics automatically fold key conclusions back into your main thread as digest cards.
- **Four-Tier Memory + `LIVE_STATE`**: Working window with adaptive context compression, durable SQLite Thread event logs (`threads.db`) with crash-safe CAS commits, long-term `MEMORY.md`, searchable corpus, and a cross-thread `LIVE_STATE` board so parallel threads stay aware of what you are actively working on.

### 4. Built-In Safety You Control Per Session

Switch autonomy level on the fly inside any conversation:

- `/ask` *(default)* — Out-of-bounds paths and dangerous shell actions pause for your explicit approval (CLI prompt, Feishu interactive card, or Web UI dialog).
- `/auto` — Kernel delegates boundary checks to a dedicated fast review model before executing. The reviewer is `permissions.auto_review_provider` (defaults to `llm.active`; thinking is disabled for the review call — a fast non-thinking model is recommended).
- `/yolo` — Full autonomy without prompts (restricted to admin principals).

---

## Quick Start (3 Minutes)

### Option 1: From Source with `uv` (Recommended)

Requires **Python 3.11+** and **[uv](https://docs.astral.sh/uv/)**.

```bash
git clone https://github.com/Osc-7/macchiatoBot.git
cd macchiatoBot
uv sync --all-extras

# 1. Interactive setup: creates a minimal config/config.yaml + .env (chmod 600)
uv run macchiato init

# 2. Verify config, API key, and environment
uv run macchiato doctor

# 3. Start your personal agent daemon (Terminal 1)
uv run macchiato-daemon

# 4. Start chatting (Terminal 2)
uv run macchiato
# or one-shot:
uv run macchiato "Summarize the git log from the last week"
```

### Option 2: Global Install via PyPI

```bash
# Core personal agent (CLI + daemon + remote worker + MCP server)
uv tool install macchiato-bot

# Optional extras:
# uv tool install 'macchiato-bot[feishu]'   # Feishu / Lark WebSocket gateway
# uv tool install 'macchiato-bot[oauth]'    # Codex OAuth provider (litellm)
# uv tool install 'macchiato-bot[docs]'     # Document conversion (markitdown)
# uv tool install 'macchiato-bot[all]'      # Everything

# Generate user-level config in ~/.config/macchiato/ and run from a dedicated data directory
# (init prompts for provider preset: deepseek default / openai / anthropic / gemini / qwen / glm / opencode / custom,
#  API key, timezone, optional Feishu)
mkdir -p ~/macchiato && cd ~/macchiato
macchiato init --global
macchiato doctor
macchiato-daemon
```

> Runtime state (`data/`, `logs/`, and IPC socket) lives relative to the directory where `macchiato-daemon` runs. Invoke `macchiato` from that same directory, or set `SCHEDULE_AUTOMATION_SOCKET=/path/to/data/automation/automation.sock`.
>
> To keep the daemon running after logout, wrap it in a systemd **user** service (`WorkingDirectory=%h/macchiato`, `ExecStart=%h/.local/bin/macchiato-daemon`, `Restart=on-failure`, `WantedBy=default.target`), then `systemctl --user daemon-reload && systemctl --user enable --now macchiato-automation && loginctl enable-linger "$USER"`. The repo-based `deploy/systemd/install.sh` automates this for git checkouts.

### Option 3: Docker Compose

Requires **Docker Compose >= 2.24**.

```bash
uv run macchiato init   # or: cp config/config.example.yaml config/config.yaml && cp .env.example .env
mkdir -p data logs

docker compose up -d
docker compose exec daemon macchiato doctor
docker compose exec -it daemon macchiato

# Optional: also start the Feishu/Lark gateway
docker compose --profile feishu up -d --build
```

### Optional Frontends

- **Feishu / Lark gateway**: install `uv tool install 'macchiato-bot[feishu]'`, run `macchiato init --enable-feishu` (or add the `feishu:` block), then start `macchiato-feishu` alongside the daemon. App permissions, event subscriptions and troubleshooting: [docs/feishu.md](docs/feishu.md).
- **DSH Web UI**: runs macchiatoBot as the agent backend of DeepSeek Harness. Requires a DSH host plus the plugin in [integrations/dsh-harness](integrations/dsh-harness/README.md); deployment notes and pitfalls: [docs/dsh-harness-bridge.md](docs/dsh-harness-bridge.md).

---

## Connect Your Laptop or GPU Box (Remote Workspace in 60s)

Give your always-on cloud agent secure, scoped access to a folder on any machine:

```bash
# 1. On the daemon host — generate a one-time worker token (stored as SHA-256 digest only)
uv run macchiato-remote gen-token --login macbook

# 2. On your laptop / GPU machine — install the lightweight worker & connect
uv tool install macchiato-remote
macchiato-remote login --server http://YOUR_SERVER:9380 --login macbook --token '<token>'
macchiato-remote start --background
```

Now, from **CLI, Feishu, or Web UI**, bind your current thread to that machine:

```text
/remote-use macbook ~/Projects/my-app
/remote-status
/cloud-use
```

Supports SSH tunnel mode (`--ssh-tunnel`), Remote MCP servers declared in `<workspace>/.macchiato/mcp.yaml`, and binary-stream attachment mirroring. See [docs/remote-workspace.md](docs/remote-workspace.md).

---

## Minimal Configuration

macchiatoBot validates configs strictly (`extra="forbid"`), and every section except `llm` ships with production-ready defaults. A complete working `config/config.yaml` is ~20 lines:

```yaml
llm:
  active: deepseek_flash        # or gpt_5.6_sol / claude_sonnet / gemini_37_flash / ...
  providers_dir: llm/providers.d
  stream: true
  max_tokens: 16384

time:
  timezone: Asia/Shanghai

command_tools:
  enabled: true
  workspace_isolation_enabled: true
  workspace_admin_memory_owners:
    - cli:root
```

- **Lookup order**: `$MACCHIATO_CONFIG` → `./config/config.yaml` → `<repo>/config/config.yaml` → `~/.config/macchiato/config.yaml`.
- **Secrets**: Store API keys in `.env` and reference them as `${ENV_VAR}`.
- **Reference templates**: [config/config.example.yaml](config/config.example.yaml) (minimal starter) and [config/config.full.example.yaml](config/config.full.example.yaml) (every schema field).

---

## Packages & Everyday Commands

| Package | Role | Installed Commands |
|---|---|---|
| `macchiato-bot` | Full Personal Agent runtime & optional channel gateways | `macchiato`, `macchiato-daemon`, `macchiato-remote`, `macchiato-feishu`, `macchiato-mcp` |
| `macchiato-remote` | Lightweight workspace worker (4 tiny dependencies) | `macchiato-remote` |

**Setup & Ops CLI:**

```bash
macchiato init [--global]      # Interactive starter config & .env generator
macchiato doctor [--json]      # Check config, credentials, extras, and daemon IPC
macchiato --version            # Print installed version
macchiato shell                # Open Kernel diagnostic console
macchiato principal ...        # Offline Principal & Thread administration
```

**Slash Commands (shared across CLI & Feishu):**

| Category | Commands |
|---|---|
| **Workspaces** | `/remote-use <login> [path] [--profile dev]`, `/remote-status`, `/remote-release`, `/cloud-use` |
| **Models** | `/model`, `/model list`, `/model <name>`, `/model add <name> --base-url ... --model ... [--switch]`, `/model reload` |
| **Threads & Sessions** | `/thread`, `/thread new [title]`, `/thread use <id>`, `/session list`, `/session switch <id>`, `/new`, `/interrupt` |
| **Permissions** | `/ask`, `/auto`, `/yolo`, `/dangerously status` |
| **MCP & Help** | `/mcp list`, `/mcp attach <name>`, `/mcp detach <name>`, `/mcp reload`, `/help` |

---

## Architecture & Documentation

Under the hood, macchiatoBot cleanly separates **reasoning (`AgentCore`)**, **safe tool & workspace execution (`AgentKernel`)**, and **durable multi-thread orchestration (`macchiato-daemon`)**.

| Topic | Documentation |
|---|---|
| Architecture & layer boundaries | [docs/architecture.md](docs/architecture.md) · [中文](docs/architecture_zh.md) |
| Remote workspaces & Remote MCP | [docs/remote-workspace.md](docs/remote-workspace.md) · [中文](docs/remote-workspace_zh.md) |
| Feishu / Lark WebSocket gateway | [docs/feishu.md](docs/feishu.md) · [中文](docs/feishu_zh.md) |
| DSH Web UI bridge | [docs/dsh-harness-bridge.md](docs/dsh-harness-bridge.md) · [中文](docs/dsh-harness-bridge_zh.md) · [Plugin README](integrations/dsh-harness/README.md) |
| Thread & AgentEndpoint persistence | [docs/thread_endpoint_zh.md](docs/thread_endpoint_zh.md) |
| Production deployment (Docker & systemd) | [deploy/README.md](deploy/README.md) |
| Optional community & campus integrations | [docs/community-integrations.md](docs/community-integrations.md) |
| Contributing, Security & Releasing | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [deploy/RELEASING.md](deploy/RELEASING.md) |

## Development

```bash
uv sync --all-groups --all-extras
uv run pytest tests/test_config.py tests/test_setup_cli.py tests/test_cli.py -v --tb=short
uv run black --check src/ tests/
uv run isort --check-only src/ tests/
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) for contributor guidelines.

## License

[MIT](LICENSE)
