# Deployment Guide (Docker Compose & systemd)

This directory contains production deployment templates for running **macchiatoBot** as a long-running service on Linux (via **Docker Compose** or **systemd**).

---

## Option 1: Docker Compose (Fastest)

Best for trying macchiatoBot quickly or running an isolated containerized daemon.

### 1. Prepare Config, Directories & Secrets

Requires **Docker Compose >= 2.24** (for `env_file` `required: false`).

```bash
# Either use the interactive wizard:
uv run macchiato init

# Or copy starter files manually:
cp config/config.example.yaml config/config.yaml
cp .env.example .env
# Edit .env and fill in your LLM API key

# Pre-create writable host directories owned by your user (default UID/GID 1000;
# override with MACCHIATO_UID / MACCHIATO_GID if your host user differs):
mkdir -p data logs
```

### 2. Start Services

```bash
# Core daemon only (binds remote worker gateway to 127.0.0.1:9380 by default;
# set MACCHIATO_REMOTE_BIND=0.0.0.0 in .env if exposing directly)
docker compose up -d

# Verify health & open interactive CLI
docker compose exec daemon macchiato doctor
docker compose exec -it daemon macchiato

# Optional: also build & start the Feishu/Lark WebSocket gateway
docker compose --profile feishu up -d --build
```

To bundle additional Python extras (e.g. `docs`, `oauth`, `all`) into the daemon image:

```bash
MACCHIATO_EXTRAS="docs oauth" docker compose up -d --build
```

Persistent state is stored on the host in `./config`, `./data`, and `./logs`.

---

## Option 2: Linux systemd (Bare-Metal / VPS)

Recommended when you want direct host access, per-tenant Linux OS user isolation (`bash_os_user_enabled: true`), or DSH Web UI integration on the same server.

> `install.sh` below expects a git checkout (`<repo>/.venv`). For `uv tool install` / PyPI installs, use a systemd **user** unit instead (see "Option 2: Global Install via PyPI" in the root README).

### Directory Contents

| Path | Purpose |
|---|---|
| `systemd/*.service.in` | Unit templates with placeholders (do not copy raw to `/etc`) |
| `systemd/macchiato.target` | Aggregate target (dynamically rendered by `install.sh` for selected services) |
| `systemd/install.sh` | Renders templates and installs units/drop-ins into `/etc/systemd/system/` |
| `systemd/50-macchiato-proxy.conf` | Optional HTTP(S) proxy + `NO_PROXY` drop-in (`--with-proxy`) |
| `systemd/50-macchiato-resource-limits.conf` | Optional cgroup memory/CPU limits for `macchiato-automation` (`--with-resource-limits`) |
| `systemd/60-macchiato-needrestart.conf` | Optional apt/needrestart guard preventing mid-turn restarts (`--with-needrestart-guard`) |

### 1. Prerequisites

```bash
cd /path/to/macchiatoBot
uv sync --all-extras     # or `uv sync` if you only need core automation + CLI
uv run macchiato init    # or prepare config/config.yaml + .env manually
uv run macchiato doctor  # verify config & credentials before installing services
```

### 2. Install Units

`install.sh` auto-detects the repository root and defaults to installing **only** `macchiato-automation.service`. Opt into additional services and hardening drop-ins with flags:

```bash
# Core daemon only:
sudo ./deploy/systemd/install.sh

# Daemon + Feishu WebSocket gateway + cgroup resource limits + needrestart guard:
sudo ./deploy/systemd/install.sh --with-feishu --with-resource-limits --with-needrestart-guard

# Preview rendered unit files without writing to /etc:
./deploy/systemd/install.sh --dry-run --with-feishu
```

Optional flags:

| Flag | Effect |
|---|---|
| `--with-feishu` | Also install `macchiato-feishu-gateway.service` |
| `--with-shuiyuan` | Also install optional community connector `macchiato-shuiyuan-connector.service` |
| `--all-services` | Equivalent to `--with-feishu --with-shuiyuan` |
| `--automation-root` | Run `macchiato-automation.service` as `root` (required for `command_tools.bash_os_user_enabled: true` + `util-linux` `runuser`) |
| `--with-proxy` | Install `50-macchiato-proxy.conf` HTTP(S) proxy drop-in (customize proxy URL / `NO_PROXY` in that file first) |
| `--with-resource-limits` | Cap `macchiato-automation` cgroup memory/CPU (edit `50-macchiato-resource-limits.conf` to fit your host RAM) |
| `--with-needrestart-guard` | Write `/etc/needrestart/conf.d/60-macchiato.conf` so Ubuntu `apt upgrade` does not auto-restart active sessions |

Positional arguments `<MACCHIATO_ROOT> [USER]` remain supported if you want to override the auto-detected path or run user.

> **Upgrading from an older 3-service deployment?**
> `install.sh` now installs only `macchiato-automation.service` by default, and optional integrations (`lark-oapi`, `litellm`, `markitdown`, `playwright`) live in optional extras. On existing hosts running Feishu and/or Shuiyuan:
> - Always sync with `uv sync --all-extras` (running bare `uv sync` removes optional extras from `.venv`).
> - Pass `--with-feishu` or `--all-services` when re-running `install.sh` so `macchiato.target` keeps all of your active services.

### 3. Enable, Start & Restart

```bash
sudo systemctl enable --now macchiato-automation.service
# If installed with --with-feishu:
sudo systemctl enable --now macchiato-feishu-gateway.service

# Or start all installed units at once (non-persistent):
sudo systemctl start macchiato.target
```

After pulling updates:

```bash
uv sync --all-extras
sudo systemctl restart macchiato-automation.service
# Restart optional gateways if enabled:
# sudo systemctl restart macchiato-feishu-gateway.service
```

### 4. Logs & Troubleshooting

```bash
journalctl -u macchiato-automation.service -f
journalctl -u macchiato-feishu-gateway.service -f
uv run macchiato doctor --require-daemon
```

`automation_daemon` also writes logs to `logs/automation_daemon.log`.

### 5. Extra Environment Variables

Unit files intentionally omit `EnvironmentFile=.env` so shell-style `export` lines in `.env` never break systemd parsing (`load_config()` loads `.env` directly via `python-dotenv`). To inject systemd-level environment variables, use:

```bash
sudo systemctl edit macchiato-automation.service
```

and add `Environment=KEY=value` under `[Service]`.

### 6. Remote Worker Tokens

Worker tokens do not require systemd environment variables. Generate a token on the daemon host:

```bash
uv run macchiato-remote gen-token --login personal
```

Only the SHA-256 digest is saved to `data/automation/remote_worker_tokens.json`; paste the printed plaintext token into `macchiato-remote login` on your local machine. See [docs/remote-workspace.md](../docs/remote-workspace.md).

### 7. Uninstall (systemd)

```bash
sudo systemctl disable --now macchiato-automation.service macchiato-feishu-gateway.service macchiato-shuiyuan-connector.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/macchiato-*.service /etc/systemd/system/macchiato.target
sudo rm -rf /etc/systemd/system/macchiato-*.service.d
sudo systemctl daemon-reload
```
