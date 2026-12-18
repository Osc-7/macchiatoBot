"""Interactive setup (`macchiato init`) and health diagnostics (`macchiato doctor`)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from agent_core.config import find_config_file, load_config, user_config_dir

_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}$")


@dataclass(frozen=True)
class ProviderPreset:
    key: str
    catalog_key: str
    label: str
    base_url: str
    model: str
    env_var: str
    protocol: str = "openai"
    vision: bool = True
    reasoning_content: bool = False
    context_window: int = 128000
    headers: dict[str, str] = field(default_factory=dict)


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "deepseek": ProviderPreset(
        key="deepseek",
        catalog_key="deepseek_flash",
        label="DeepSeek (api.deepseek.com)",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-flash",
        env_var="DEEPSEEK_API_KEY",
        vision=True,
        reasoning_content=True,
        context_window=1048576,
    ),
    "openai": ProviderPreset(
        key="openai",
        catalog_key="gpt_5.6_sol",
        label="OpenAI (api.openai.com)",
        base_url="https://api.openai.com/v1",
        model="gpt-5.6-sol",
        env_var="OPENAI_API_KEY",
        vision=True,
        context_window=1050000,
    ),
    "anthropic": ProviderPreset(
        key="anthropic",
        catalog_key="claude_sonnet",
        label="Anthropic Claude (api.anthropic.com)",
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-4-6",
        env_var="ANTHROPIC_API_KEY",
        protocol="anthropic",
        vision=True,
        reasoning_content=True,
        context_window=200000,
    ),
    "gemini": ProviderPreset(
        key="gemini",
        catalog_key="gemini_37_flash",
        label="Google Gemini (generativelanguage.googleapis.com)",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.7-flash",
        env_var="GEMINI_API_KEY",
        vision=True,
        reasoning_content=True,
        context_window=1048576,
    ),
    "qwen": ProviderPreset(
        key="qwen",
        catalog_key="qwen_3.8_max",
        label="Qwen / DashScope (dashscope.aliyuncs.com)",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen3.8-max",
        env_var="DASHSCOPE_API_KEY",
        vision=True,
        context_window=1000000,
    ),
    "glm": ProviderPreset(
        key="glm",
        catalog_key="glm5.3",
        label="Zhipu GLM (open.bigmodel.cn)",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        model="glm-5.3",
        env_var="GLM_API_KEY",
        vision=False,
        reasoning_content=True,
        context_window=1000000,
    ),
    "opencode": ProviderPreset(
        key="opencode",
        catalog_key="oc_deepseek_v41_flash",
        label="OpenCode Go (opencode.ai, $10/mo subscription)",
        base_url="https://opencode.ai/inference/openai/v1",
        model="opencode-go/deepseek-v4.1-flash",
        env_var="OPENCODE_API_KEY",
        headers={"x-opencode-session": "macchiato-static-0001"},
        vision=True,
        reasoning_content=True,
        context_window=1000000,
    ),
}


def get_package_version() -> str:
    """Return installed `macchiato-bot` version, falling back to `pyproject.toml`."""
    try:
        return importlib.metadata.version("macchiato-bot")
    except importlib.metadata.PackageNotFoundError:
        pass
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        match = re.search(
            r'^version\s*=\s*"([^"]+)"',
            pyproject.read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        )
        if match:
            return match.group(1)
    return "0.0.0-dev"


def _prompt(
    question: str,
    default: str = "",
    *,
    input_fn: Callable[[str], str] = input,
) -> str:
    suffix = f" [{default}]" if default else ""
    raw = input_fn(f"{question}{suffix}: ").strip()
    return raw if raw else default


def _format_env_value(value: str) -> str:
    """Quote values that python-dotenv would otherwise misparse (spaces, `#`, quotes)."""
    if value == "" or re.fullmatch(r"[A-Za-z0-9_./:@+\-=,]+", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_env_line_key(line: str) -> Optional[tuple[str, str]]:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    key, value = stripped.split("=", 1)
    key = key.strip()
    if key.startswith("export "):
        key = key[len("export ") :].strip()
    return key, value.strip().strip('"').strip("'")


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Create or update KEY=VALUE lines in `.env` (mode 0600), preserving other entries.

    Safety rules:
    - An empty update value never overwrites an existing non-empty value (so re-running
      `macchiato init --force` cannot wipe secrets).
    - The file is written atomically to a temp file created with mode 0600.
    """
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        parsed = _parse_env_line_key(line)
        if parsed is not None and parsed[0] in remaining:
            key, existing = parsed
            val = remaining.pop(key)
            if val == "" and existing:
                new_lines.append(line)  # keep existing secret
            else:
                new_lines.append(f"{key}={_format_env_value(val)}")
            continue
        new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for key, val in remaining.items():
            new_lines.append(f"{key}={_format_env_value(val)}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = env_path.with_name(env_path.name + ".tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(new_lines) + "\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, env_path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _render_starter_config(
    *,
    active_key: str,
    use_providers_dir: bool,
    inline_provider: Optional[dict[str, Any]],
    timezone: str,
    enable_feishu: bool,
) -> str:
    llm_block: dict[str, Any] = {
        "active": active_key,
        "stream": True,
        "max_tokens": 16384,
    }
    if use_providers_dir:
        llm_block["providers_dir"] = "llm/providers.d"
    if inline_provider is not None:
        llm_block["providers"] = {active_key: inline_provider}

    doc: dict[str, Any] = {
        "llm": llm_block,
        "time": {"timezone": timezone},
        "command_tools": {
            "enabled": True,
            "workspace_isolation_enabled": True,
            "workspace_admin_memory_owners": ["cli:root"],
        },
    }
    if enable_feishu:
        doc["feishu"] = {
            "enabled": True,
            "app_id": "${FEISHU_APP_ID}",
            "app_secret": "${FEISHU_APP_SECRET}",
            "verification_token": "${FEISHU_VERIFICATION_TOKEN}",
            "encrypt_key": "${FEISHU_ENCRYPT_KEY}",
            "automation_activity_enabled": True,
            "automation_activity_chat_id": "${FEISHU_AUTOMATION_CHAT_ID}",
        }

    header = (
        "# Generated by `macchiato init`.\n"
        "# Secrets live in `.env` via ${ENV_VAR} placeholders.\n"
        "# Full schema reference: config/config.full.example.yaml\n\n"
    )
    return header + yaml.safe_dump(
        doc, allow_unicode=True, sort_keys=False, default_flow_style=False
    )


def _resolve_init_paths(
    *, target_dir: Optional[str], use_global: bool
) -> tuple[Path, Path, bool]:
    """Return `(config_path, env_path, has_providers_dir)`."""
    if use_global:
        base = user_config_dir()
        cfg_path = base / "config.yaml"
        env_path = base / ".env"
        has_providers_dir = (base / "llm" / "providers.d").is_dir()
        return cfg_path, env_path, has_providers_dir

    root = Path(target_dir).expanduser().resolve() if target_dir else Path.cwd()
    cfg_path = root / "config" / "config.yaml"
    env_path = root / ".env"
    has_providers_dir = (root / "config" / "llm" / "providers.d").is_dir()
    return cfg_path, env_path, has_providers_dir


def run_init(
    argv: list[str],
    *,
    input_fn: Callable[[str], str] = input,
) -> int:
    parser = argparse.ArgumentParser(
        prog="macchiato init",
        description="Generate a minimal macchiatoBot config.yaml and .env file.",
    )
    parser.add_argument(
        "--provider",
        choices=[*PROVIDER_PRESETS.keys(), "custom"],
        default=None,
        help="LLM provider preset (deepseek, openai, anthropic, gemini, qwen, glm, custom)",
    )
    parser.add_argument("--model", default=None, help="Override provider model ID")
    parser.add_argument("--base-url", default=None, help="Override API base URL")
    parser.add_argument(
        "--protocol",
        choices=["openai", "anthropic", "gemini"],
        default=None,
        help="API protocol (openai | anthropic | gemini)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="API key value to store in .env (never written into config.yaml)",
    )
    parser.add_argument(
        "--timezone",
        default=None,
        help="IANA timezone (default: Asia/Shanghai)",
    )
    parser.add_argument(
        "--enable-feishu",
        action="store_true",
        help="Include Feishu/Lark gateway configuration block",
    )
    parser.add_argument(
        "--dir",
        dest="target_dir",
        default=None,
        help="Project directory to write config/config.yaml and .env into (default: cwd)",
    )
    parser.add_argument(
        "--global",
        dest="use_global",
        action="store_true",
        help="Write to ~/.config/macchiato/ (recommended for global `uv tool install`)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing config.yaml if present",
    )
    parser.add_argument(
        "-y",
        "--non-interactive",
        action="store_true",
        help="Use defaults/flags without interactive prompts",
    )
    args = parser.parse_args(argv)

    cfg_path, env_path, has_providers_dir = _resolve_init_paths(
        target_dir=args.target_dir, use_global=args.use_global
    )

    if cfg_path.exists() and not args.force:
        print(f"Config already exists: {cfg_path}")
        print(
            "Re-run with --force to overwrite, or run `macchiato doctor` to inspect it."
        )
        return 1

    interactive = not args.non_interactive
    provider_choice = args.provider
    if provider_choice is None:
        if interactive:
            print("Select your default LLM provider:")
            ordered = list(PROVIDER_PRESETS.keys()) + ["custom"]
            for idx, key in enumerate(ordered, start=1):
                desc = (
                    PROVIDER_PRESETS[key].label
                    if key in PROVIDER_PRESETS
                    else "Custom OpenAI/Anthropic-compatible endpoint"
                )
                print(f"  {idx}. {key:<10} - {desc}")
            choice = _prompt("Provider (name or number)", "deepseek", input_fn=input_fn)
            if choice.isdigit() and 1 <= int(choice) <= len(ordered):
                provider_choice = ordered[int(choice) - 1]
            elif choice in ordered:
                provider_choice = choice
            else:
                print(f"Unknown provider: {choice}")
                return 2
        else:
            provider_choice = "deepseek"

    preset = PROVIDER_PRESETS.get(provider_choice)
    custom_overrides = bool(args.model or args.base_url or args.protocol)

    if preset is not None and not custom_overrides:
        env_var = preset.env_var
        base_url = preset.base_url
        model = preset.model
        protocol = preset.protocol
        active_key = preset.catalog_key if has_providers_dir else preset.key
        use_providers_dir = has_providers_dir
        inline_provider: Optional[dict[str, Any]] = (
            None
            if has_providers_dir
            else {
                "label": preset.label,
                "base_url": base_url,
                "api_key": f"${{{env_var}}}",
                "model": model,
                **({"headers": dict(preset.headers)} if preset.headers else {}),
                **({"protocol": protocol} if protocol != "openai" else {}),
                "capabilities": {
                    "vision": preset.vision,
                    "function_calling": True,
                    "parallel_tool_calls": True,
                    "reasoning_content": preset.reasoning_content,
                    "context_window": preset.context_window,
                },
            }
        )
    else:
        default_url = preset.base_url if preset else "https://api.openai.com/v1"
        default_model = preset.model if preset else "gpt-4o"
        default_env = preset.env_var if preset else "CUSTOM_LLM_API_KEY"
        default_proto = preset.protocol if preset else "openai"
        base_url = args.base_url or (
            _prompt("API Base URL", default_url, input_fn=input_fn)
            if interactive
            else default_url
        )
        model = args.model or (
            _prompt("Model ID", default_model, input_fn=input_fn)
            if interactive
            else default_model
        )
        protocol = args.protocol or (
            _prompt(
                "Protocol (openai/anthropic/gemini)", default_proto, input_fn=input_fn
            )
            if interactive
            else default_proto
        )
        protocol = protocol.strip().lower()
        if protocol not in {"openai", "anthropic", "gemini"}:
            print(
                f"Unsupported protocol: {protocol!r} (expected openai/anthropic/gemini)"
            )
            return 2
        env_var = default_env
        active_key = provider_choice
        use_providers_dir = has_providers_dir
        inline_provider = {
            "label": model,
            "base_url": base_url,
            "api_key": f"${{{env_var}}}",
            "model": model,
            **({"protocol": protocol} if protocol != "openai" else {}),
            "capabilities": {
                "vision": True,
                "function_calling": True,
                "parallel_tool_calls": True,
            },
        }

    api_key = args.api_key
    if api_key is None and interactive:
        api_key = _prompt(
            f"{env_var} (leave blank to fill in {env_path.name} later)",
            "",
            input_fn=input_fn,
        )

    timezone = args.timezone
    if timezone is None:
        timezone = (
            _prompt("Timezone", "Asia/Shanghai", input_fn=input_fn)
            if interactive
            else "Asia/Shanghai"
        )

    enable_feishu = args.enable_feishu
    if not enable_feishu and interactive:
        ans = _prompt("Enable Feishu/Lark gateway now? (y/N)", "N", input_fn=input_fn)
        enable_feishu = ans.lower() in {"y", "yes"}

    cfg_text = _render_starter_config(
        active_key=active_key,
        use_providers_dir=use_providers_dir,
        inline_provider=inline_provider,
        timezone=timezone,
        enable_feishu=enable_feishu,
    )
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(cfg_text, encoding="utf-8")

    env_updates: dict[str, str] = {env_var: api_key or ""}
    if enable_feishu:
        env_updates.setdefault("FEISHU_APP_ID", "")
        env_updates.setdefault("FEISHU_APP_SECRET", "")
        env_updates.setdefault("FEISHU_VERIFICATION_TOKEN", "")
        env_updates.setdefault("FEISHU_ENCRYPT_KEY", "")
        env_updates.setdefault("FEISHU_AUTOMATION_CHAT_ID", "")
    _upsert_env_file(env_path, env_updates)

    print(f"Wrote config: {cfg_path}")
    print(f"Updated env:  {env_path} (chmod 600)")
    print("\nNext steps:")
    if not api_key:
        print(f"  1. Add your {env_var} in {env_path}")
        print("  2. Verify setup:  macchiato doctor")
        print("  3. Start daemon:  macchiato-daemon")
        print("  4. Start chat:    macchiato")
    else:
        print("  1. Verify setup:  macchiato doctor")
        print("  2. Start daemon:  macchiato-daemon")
        print("  3. Start chat:    macchiato")
    if args.use_global:
        print(
            "\nNote: Runtime data (`data/`, `logs/`, IPC socket) is stored relative to the\n"
            "working directory where `macchiato-daemon` runs. Start both `macchiato-daemon`\n"
            "and `macchiato` from a dedicated directory (e.g. `mkdir -p ~/macchiato && cd ~/macchiato`),\n"
            "or set SCHEDULE_AUTOMATION_SOCKET=/path/to/data/automation/automation.sock."
        )
    return 0


@dataclass
class CheckResult:
    name: str
    status: str  # "OK" | "WARN" | "FAIL"
    detail: str
    hint: str = ""


async def _ping_daemon(socket_path: str) -> bool:
    from system.automation import AutomationIPCClient

    client = AutomationIPCClient(owner_id="root", source="cli", socket_path=socket_path)
    try:
        return await asyncio.wait_for(client.ping(), timeout=2.0)
    except Exception:
        return False


def _has_module(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def _is_unresolved_secret(value: Optional[str]) -> bool:
    if not value or not str(value).strip():
        return True
    return bool(_ENV_PLACEHOLDER_RE.match(str(value).strip()))


def collect_doctor_checks(
    *,
    config_path: Optional[Path] = None,
    socket_path: Optional[str] = None,
    check_daemon: bool = True,
) -> list[CheckResult]:
    checks: list[CheckResult] = []

    # 1. Python & version
    py_ver = (
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
    pkg_ver = get_package_version()
    checks.append(
        CheckResult(
            name="runtime",
            status="OK" if sys.version_info >= (3, 11) else "FAIL",
            detail=f"Python {py_ver}, macchiato-bot {pkg_ver}",
            hint="" if sys.version_info >= (3, 11) else "Python >= 3.11 is required.",
        )
    )

    # 2. Bundled system prompts
    prompts_dir = (
        Path(__file__).resolve().parents[1] / "agent_core" / "prompts" / "system"
    )
    required_prompts = ("identity.md", "soul.md", "agents.md", "tools_kernel.md")
    missing_prompts = [p for p in required_prompts if not (prompts_dir / p).is_file()]
    if not missing_prompts:
        checks.append(
            CheckResult(
                name="prompts",
                status="OK",
                detail=f"System prompts available ({prompts_dir})",
            )
        )
    else:
        checks.append(
            CheckResult(
                name="prompts",
                status="FAIL",
                detail=f"Missing system prompts: {', '.join(missing_prompts)}",
                hint="Reinstall macchiato-bot (package-data must include agent_core/prompts/**/*.md).",
            )
        )

    # 3. Config file discovery & validation
    cfg = None
    resolved_cfg_path: Optional[Path] = None
    try:
        resolved_cfg_path = (
            Path(config_path).expanduser() if config_path else find_config_file()
        )
        cfg = load_config(resolved_cfg_path)
        checks.append(
            CheckResult(
                name="config",
                status="OK",
                detail=f"Valid config loaded from {resolved_cfg_path}",
            )
        )
    except FileNotFoundError as exc:
        checks.append(
            CheckResult(
                name="config",
                status="FAIL",
                detail=str(exc),
                hint="Run `macchiato init` to create a starter config.",
            )
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            CheckResult(
                name="config",
                status="FAIL",
                detail=f"Config validation failed ({resolved_cfg_path}): {exc}",
                hint="Check unknown/misspelled keys against config/config.full.example.yaml.",
            )
        )

    # 4. Active LLM provider & credentials
    if cfg is not None:
        providers = cfg.llm.providers or {}
        active_key = cfg.llm.active or next(iter(providers.keys()), None)
        entry = providers.get(active_key) if active_key else None
        if entry is None:
            checks.append(
                CheckResult(
                    name="llm",
                    status="FAIL",
                    detail=f"Active provider {active_key!r} not found in catalog ({len(providers)} providers).",
                    hint="Set llm.active to a valid key from config/llm/providers.d/*.yaml or inline llm.providers.",
                )
            )
        elif (entry.protocol or "").lower() == "codex_oauth":
            has_litellm = _has_module("litellm")
            auth_exists = bool(
                entry.auth_file and Path(entry.auth_file).expanduser().is_file()
            )
            if not has_litellm:
                checks.append(
                    CheckResult(
                        name="llm",
                        status="FAIL",
                        detail=f"Active provider {active_key} uses codex_oauth, but `litellm` is not installed.",
                        hint="Install with `uv pip install 'macchiato-bot[oauth]'` or `uv sync --all-extras`.",
                    )
                )
            elif not auth_exists:
                checks.append(
                    CheckResult(
                        name="llm",
                        status="WARN",
                        detail=f"Active provider {active_key} (codex_oauth) missing auth_file: {entry.auth_file}",
                        hint="Run OAuth login to populate the token file.",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        name="llm",
                        status="OK",
                        detail=f"Active provider: {active_key} ({entry.model}, protocol=codex_oauth, {len(providers)} total)",
                    )
                )
        else:
            if _is_unresolved_secret(entry.api_key):
                checks.append(
                    CheckResult(
                        name="llm",
                        status="WARN",
                        detail=f"Active provider {active_key} ({entry.model}) has empty/unresolved api_key ({entry.api_key!r}).",
                        hint="Set the API key in `.env` or environment variables before running turns.",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        name="llm",
                        status="OK",
                        detail=f"Active provider: {active_key} ({entry.model}, {len(providers)} catalog entries)",
                    )
                )

        # 5. Optional integrations check
        if cfg.feishu.enabled:
            missing_items: list[str] = []
            if not _has_module("lark_oapi"):
                # The daemon itself does not need lark-oapi; only the separate
                # `macchiato-feishu` gateway process does (it may live in another
                # environment/container), so this is a warning, not a failure.
                checks.append(
                    CheckResult(
                        name="feishu-sdk",
                        status="WARN",
                        detail="`lark-oapi` not installed in this environment",
                        hint="Needed only where `macchiato-feishu` runs: install `macchiato-bot[feishu]`.",
                    )
                )
            if _is_unresolved_secret(cfg.feishu.app_id):
                missing_items.append("FEISHU_APP_ID")
            if _is_unresolved_secret(cfg.feishu.app_secret):
                missing_items.append("FEISHU_APP_SECRET")
            if missing_items:
                checks.append(
                    CheckResult(
                        name="feishu",
                        status="FAIL",
                        detail=f"Feishu enabled but missing: {', '.join(missing_items)}",
                        hint="Populate Feishu credentials in `.env` (see docs/feishu.md).",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        name="feishu",
                        status="OK",
                        detail="Feishu credentials configured",
                    )
                )

        if cfg.memory.qmd_enabled:
            if shutil.which(cfg.memory.qmd_command):
                checks.append(
                    CheckResult(
                        name="qmd",
                        status="OK",
                        detail=f"Found `{cfg.memory.qmd_command}` on PATH",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        name="qmd",
                        status="WARN",
                        detail=f"memory.qmd_enabled=true but `{cfg.memory.qmd_command}` is not on PATH",
                        hint="Install qmd or set `memory.qmd_enabled: false` in config.yaml.",
                    )
                )

    # 6. Daemon IPC check
    if check_daemon:
        from system.automation import default_socket_path

        sock = (
            socket_path
            or os.getenv("SCHEDULE_AUTOMATION_SOCKET", "").strip()
            or default_socket_path()
        )
        try:
            reachable = asyncio.run(_ping_daemon(sock))
        except RuntimeError:
            reachable = False
        checks.append(_daemon_check_result(sock, reachable))

    return checks


def _daemon_check_result(sock: str, reachable: bool) -> CheckResult:
    if reachable:
        return CheckResult(
            name="daemon", status="OK", detail=f"Daemon reachable via IPC ({sock})"
        )
    return CheckResult(
        name="daemon",
        status="WARN",
        detail=f"Daemon not reachable at {sock}",
        hint="Start it with `macchiato-daemon` (or `uv run automation_daemon.py`).",
    )


async def collect_doctor_checks_async(
    *,
    config_path: Optional[Path] = None,
    socket_path: Optional[str] = None,
    check_daemon: bool = True,
) -> list[CheckResult]:
    """Async variant of `collect_doctor_checks` safe inside an active event loop."""
    checks = collect_doctor_checks(
        config_path=config_path,
        socket_path=socket_path,
        check_daemon=False,
    )
    if check_daemon:
        from system.automation import default_socket_path

        sock = (
            socket_path
            or os.getenv("SCHEDULE_AUTOMATION_SOCKET", "").strip()
            or default_socket_path()
        )
        reachable = await _ping_daemon(sock)
        checks.append(_daemon_check_result(sock, reachable))
    return checks


def _format_and_exit_doctor(
    checks: list[CheckResult], *, as_json: bool, require_daemon: bool
) -> int:
    if as_json:
        print(json.dumps([asdict(c) for c in checks], ensure_ascii=False, indent=2))
    else:
        for item in checks:
            print(f"[{item.status:<4}] {item.name:<8} {item.detail}")
            if item.hint and item.status != "OK":
                print(f"               -> {item.hint}")

    has_fail = any(c.status == "FAIL" for c in checks)
    daemon_down = require_daemon and any(
        c.name == "daemon" and c.status != "OK" for c in checks
    )
    return 1 if (has_fail or daemon_down) else 0


def _build_doctor_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="macchiato doctor",
        description="Inspect macchiatoBot config, credentials, optional extras, and daemon status.",
    )
    parser.add_argument("--config", default=None, help="Explicit path to config.yaml")
    parser.add_argument("--socket", default=None, help="Explicit IPC socket path")
    parser.add_argument(
        "--json", dest="as_json", action="store_true", help="Output JSON report"
    )
    parser.add_argument(
        "--require-daemon",
        action="store_true",
        help="Exit non-zero if the automation daemon is not currently running",
    )
    parser.add_argument(
        "--daemon-only",
        action="store_true",
        help="Only check daemon IPC reachability (for container/service healthchecks)",
    )
    return parser


def _daemon_only_checks(socket_path: Optional[str]) -> list[CheckResult]:
    from system.automation import default_socket_path

    sock = (
        socket_path
        or os.getenv("SCHEDULE_AUTOMATION_SOCKET", "").strip()
        or default_socket_path()
    )
    try:
        reachable = asyncio.run(_ping_daemon(sock))
    except RuntimeError:
        reachable = False
    return [_daemon_check_result(sock, reachable)]


def run_doctor(argv: list[str]) -> int:
    args = _build_doctor_parser().parse_args(argv)
    if args.daemon_only:
        checks = _daemon_only_checks(args.socket)
        return _format_and_exit_doctor(
            checks, as_json=args.as_json, require_daemon=True
        )
    checks = collect_doctor_checks(
        config_path=Path(args.config) if args.config else None,
        socket_path=args.socket,
    )
    return _format_and_exit_doctor(
        checks, as_json=args.as_json, require_daemon=args.require_daemon
    )


async def run_doctor_async(argv: list[str]) -> int:
    args = _build_doctor_parser().parse_args(argv)
    if args.daemon_only:
        from system.automation import default_socket_path

        sock = (
            args.socket
            or os.getenv("SCHEDULE_AUTOMATION_SOCKET", "").strip()
            or default_socket_path()
        )
        checks = [_daemon_check_result(sock, await _ping_daemon(sock))]
        return _format_and_exit_doctor(
            checks, as_json=args.as_json, require_daemon=True
        )
    checks = await collect_doctor_checks_async(
        config_path=Path(args.config) if args.config else None,
        socket_path=args.socket,
    )
    return _format_and_exit_doctor(
        checks, as_json=args.as_json, require_daemon=args.require_daemon
    )
