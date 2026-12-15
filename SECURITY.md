# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in **macchiatoBot** or **macchiato-remote** (such as workspace escape, privilege escalation, auth bypass, or secret leakage), **please do not open a public issue**.

Instead, please report it privately using GitHub Security Advisories:

- https://github.com/Osc-7/macchiatoBot/security/advisories/new

Include:
- Affected component and version (`macchiato --version` / `macchiato-remote --version`)
- Steps to reproduce or proof of concept
- Potential impact and any suggested mitigation

## Security Model & Operational Guidance

macchiatoBot is a tool-executing agent daemon capable of running shell commands, accessing files, and bridging remote machines. Please follow these hardening practices when deploying:

- **Secrets management**: Store API keys and tokens only in `.env` (`chmod 600`) or systemd override environment files. Never commit `.env`, `config/config.yaml`, `config/dashboard_auth.yaml`, or `src/agent_core/prompts/system/user.md`.
- **Approval modes**: Default permission mode is `/ask` (human approval required for out-of-bounds paths and dangerous commands). Only enable `/auto` with a dedicated fast review model, and restrict `/yolo` to trusted admin principals.
- **Workspace isolation**: Keep `command_tools.workspace_isolation_enabled: true`. For multi-tenant Linux deployments, consider `command_tools.bash_os_user_enabled: true` (per-tenant Linux users via `runuser`) with tightly restricted host access.
- **Remote workspaces**: `macchiato-remote` tokens are stored only as SHA-256 digests on the daemon host (`data/automation/remote_worker_tokens.json`). Prefer the `strict` or `dev` permission profile, and use `--ssh-tunnel` or TLS reverse proxy when traversing untrusted networks.
- **Local IPC authentication**: CLI IPC connections verify the calling UID via `SO_PEERCRED`; Feishu and DSH gateways authenticate with per-channel tokens.
