"""Unit tests for `macchiato init`, `macchiato doctor`, and CLI subcommand dispatch."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

import main as cli_module
from agent_core.config import load_config, reset_config
from macchiato_bot_cli.setup_cli import (
    collect_doctor_checks,
    get_package_version,
    run_doctor,
    run_doctor_async,
    run_init,
)


@pytest.fixture(autouse=True)
def _isolate_env_and_cwd(tmp_path: Path, monkeypatch):
    """Snapshot/restore os.environ and isolate cwd & XDG so tests never leak secrets."""
    saved_env = os.environ.copy()
    reset_config()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_isolated"))
    monkeypatch.delenv("MACCHIATO_CONFIG", raising=False)
    try:
        yield
    finally:
        reset_config()
        os.environ.clear()
        os.environ.update(saved_env)


class TestMacchiatoInit:
    def test_non_interactive_standalone_init_loads_cleanly(self, tmp_path: Path):
        os.environ.pop("DEEPSEEK_API_KEY", None)
        rc = run_init(
            [
                "-y",
                "--provider",
                "deepseek",
                "--api-key",
                "sk-test-123",
                "--dir",
                str(tmp_path),
            ]
        )
        assert rc == 0

        cfg_path = tmp_path / "config" / "config.yaml"
        env_path = tmp_path / ".env"
        assert cfg_path.is_file()
        assert env_path.is_file()
        assert (os.stat(env_path).st_mode & 0o777) == 0o600
        assert "sk-test-123" not in cfg_path.read_text(encoding="utf-8")
        assert "DEEPSEEK_API_KEY=sk-test-123" in env_path.read_text(encoding="utf-8")

        cfg = load_config(cfg_path)
        assert cfg.llm.active == "deepseek"
        assert cfg.llm.providers["deepseek"].api_key == "sk-test-123"

    def test_init_opencode_preset_inline_writes_headers(self, tmp_path: Path):
        os.environ.pop("OPENCODE_API_KEY", None)
        rc = run_init(
            [
                "-y",
                "--provider",
                "opencode",
                "--api-key",
                "oc_sk_test",
                "--dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        cfg = load_config(tmp_path / "config" / "config.yaml")
        assert cfg.llm.active == "opencode"
        provider = cfg.llm.providers["opencode"]
        assert provider.base_url == "https://opencode.ai/inference/openai/v1"
        assert provider.model == "opencode-go/deepseek-v4.1-flash"
        assert provider.headers == {"x-opencode-session": "macchiato-static-0001"}
        assert provider.api_key == "oc_sk_test"
        assert "OPENCODE_API_KEY=oc_sk_test" in (tmp_path / ".env").read_text(
            encoding="utf-8"
        )

    def test_init_opencode_preset_with_providers_dir_uses_catalog_key(
        self, tmp_path: Path
    ):
        (tmp_path / "config" / "llm" / "providers.d").mkdir(parents=True)
        rc = run_init(
            [
                "-y",
                "--provider",
                "opencode",
                "--api-key",
                "oc_sk_test",
                "--dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        doc = yaml.safe_load(
            (tmp_path / "config" / "config.yaml").read_text(encoding="utf-8")
        )
        assert doc["llm"]["active"] == "oc_deepseek_v41_flash"
        assert doc["llm"]["providers_dir"] == "llm/providers.d"
        assert "providers" not in doc["llm"]
        template = (
            Path(__file__).resolve().parents[1]
            / "config"
            / "llm"
            / "providers.d"
            / "opencode.yaml"
        )
        assert "oc_deepseek_v41_flash" in yaml.safe_load(
            template.read_text(encoding="utf-8")
        )

    def test_init_force_preserves_existing_non_empty_secrets_in_env(
        self, tmp_path: Path
    ):
        os.environ.pop("DEEPSEEK_API_KEY", None)
        os.environ.pop("FEISHU_APP_ID", None)
        os.environ.pop("FEISHU_APP_SECRET", None)

        env_path = tmp_path / ".env"
        env_path.write_text(
            "DEEPSEEK_API_KEY=sk-existing-secret\n"
            "FEISHU_APP_ID=cli_existing\n"
            "FEISHU_APP_SECRET=sec_existing\n"
            "OTHER_KEY=keep-me\n",
            encoding="utf-8",
        )

        # Re-running with --force and --enable-feishu without --api-key must NOT blank secrets.
        rc = run_init(
            [
                "-y",
                "--force",
                "--provider",
                "deepseek",
                "--enable-feishu",
                "--dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        env_text = env_path.read_text(encoding="utf-8")
        assert "DEEPSEEK_API_KEY=sk-existing-secret" in env_text
        assert "FEISHU_APP_ID=cli_existing" in env_text
        assert "FEISHU_APP_SECRET=sec_existing" in env_text
        assert "OTHER_KEY=keep-me" in env_text
        assert "FEISHU_VERIFICATION_TOKEN=" in env_text

    def test_init_quotes_special_characters_in_env_value(self, tmp_path: Path):
        os.environ.pop("OPENAI_API_KEY", None)
        rc = run_init(
            [
                "-y",
                "--provider",
                "openai",
                "--api-key",
                "sk-part1 #part2",
                "--dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        cfg = load_config(tmp_path / "config" / "config.yaml")
        assert cfg.llm.providers["openai"].api_key == "sk-part1 #part2"

    def test_init_rejects_invalid_interactive_protocol(self, tmp_path: Path):
        answers = iter(["custom", "https://example.test/v1", "my-model", "bogus-proto"])
        rc = run_init(
            ["--dir", str(tmp_path)],
            input_fn=lambda _prompt: next(answers),
        )
        assert rc == 2
        assert not (tmp_path / "config" / "config.yaml").exists()

    def test_init_with_existing_providers_dir_references_catalog(self, tmp_path: Path):
        os.environ.pop("OPENAI_API_KEY", None)
        prov_dir = tmp_path / "config" / "llm" / "providers.d"
        prov_dir.mkdir(parents=True)
        (prov_dir / "openai.yaml").write_text(
            'gpt_5.6_sol:\n  base_url: "https://api.openai.com/v1"\n'
            '  api_key: "${OPENAI_API_KEY}"\n  model: "gpt-5.6-sol"\n',
            encoding="utf-8",
        )

        rc = run_init(
            [
                "-y",
                "--provider",
                "openai",
                "--api-key",
                "sk-openai-test",
                "--enable-feishu",
                "--dir",
                str(tmp_path),
            ]
        )
        assert rc == 0

        cfg_path = tmp_path / "config" / "config.yaml"
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        assert raw["llm"]["providers_dir"] == "llm/providers.d"
        assert raw["llm"]["active"] == "gpt_5.6_sol"
        assert raw["feishu"]["enabled"] is True

        cfg = load_config(cfg_path)
        assert cfg.llm.providers["gpt_5.6_sol"].api_key == "sk-openai-test"

    def test_init_refuses_overwrite_without_force(self, tmp_path: Path):
        cfg_path = tmp_path / "config" / "config.yaml"
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text("existing: true\n", encoding="utf-8")

        assert run_init(["-y", "--dir", str(tmp_path)]) == 1
        assert cfg_path.read_text(encoding="utf-8") == "existing: true\n"

        assert run_init(["-y", "--force", "--dir", str(tmp_path)]) == 0
        assert "llm:" in cfg_path.read_text(encoding="utf-8")

    def test_init_global_uses_xdg_config_home(self, tmp_path: Path, capsys):
        rc = run_init(["-y", "--global", "--provider", "anthropic"])
        assert rc == 0
        cfg_path = tmp_path / "xdg_isolated" / "macchiato" / "config.yaml"
        assert cfg_path.is_file()
        cfg = load_config(cfg_path)
        assert cfg.llm.providers["anthropic"].protocol == "anthropic"
        assert "SCHEDULE_AUTOMATION_SOCKET" in capsys.readouterr().out


class TestMacchiatoDoctor:
    def test_doctor_reports_ok_for_valid_config(self, tmp_path: Path, capsys):
        os.environ["OPENAI_API_KEY"] = "sk-live-test"
        cfg_path = tmp_path / "config" / "config.yaml"
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text(
            "llm:\n  active: openai\n  providers:\n    openai:\n"
            '      base_url: "https://api.openai.com/v1"\n'
            '      api_key: "${OPENAI_API_KEY}"\n'
            '      model: "gpt-5.6-sol"\n',
            encoding="utf-8",
        )
        rc = run_doctor(
            [
                "--config",
                str(cfg_path),
                "--socket",
                str(tmp_path / "missing.sock"),
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        by_name = {item["name"]: item for item in out}
        assert by_name["runtime"]["status"] == "OK"
        assert by_name["prompts"]["status"] == "OK"
        assert by_name["config"]["status"] == "OK"
        assert by_name["llm"]["status"] == "OK"
        assert by_name["daemon"]["status"] == "WARN"

    def test_doctor_fails_on_missing_config(self, tmp_path: Path):
        checks = collect_doctor_checks(
            config_path=tmp_path / "does_not_exist.yaml",
            check_daemon=False,
        )
        by_name = {item.name: item for item in checks}
        assert by_name["config"].status == "FAIL"

    def test_doctor_warns_on_unresolved_api_key(self, tmp_path: Path):
        os.environ.pop("MISSING_PROVIDER_KEY", None)
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "llm:\n  active: p\n  providers:\n    p:\n"
            '      base_url: "https://example.test/v1"\n'
            '      api_key: "${MISSING_PROVIDER_KEY}"\n'
            '      model: "m"\n',
            encoding="utf-8",
        )
        checks = collect_doctor_checks(config_path=cfg_path, check_daemon=False)
        by_name = {item.name: item for item in checks}
        assert by_name["config"].status == "OK"
        assert by_name["llm"].status == "WARN"

    def test_doctor_missing_lark_oapi_is_warn_not_fail(self, tmp_path: Path):
        os.environ["OPENAI_API_KEY"] = "sk-live"
        os.environ["FEISHU_APP_ID"] = "cli_123"
        os.environ["FEISHU_APP_SECRET"] = "sec_456"
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "llm:\n  active: p\n  providers:\n    p:\n"
            '      base_url: "https://example.test/v1"\n'
            '      api_key: "${OPENAI_API_KEY}"\n'
            '      model: "m"\n'
            "feishu:\n  enabled: true\n"
            '  app_id: "${FEISHU_APP_ID}"\n'
            '  app_secret: "${FEISHU_APP_SECRET}"\n',
            encoding="utf-8",
        )
        with patch("macchiato_bot_cli.setup_cli._has_module", return_value=False):
            checks = collect_doctor_checks(config_path=cfg_path, check_daemon=False)
        by_name = {item.name: item for item in checks}
        assert by_name["feishu-sdk"].status == "WARN"
        assert by_name["feishu"].status == "OK"
        assert not any(c.status == "FAIL" for c in checks)

    def test_doctor_codex_oauth_checks(self, tmp_path: Path):
        auth_file = tmp_path / "oauth.json"
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "llm:\n  active: codex\n  providers:\n    codex:\n"
            '      protocol: "codex_oauth"\n'
            '      base_url: "https://chatgpt.com/backend-api/codex/responses"\n'
            '      model: "gpt-5.6-sol"\n'
            f'      auth_file: "{auth_file}"\n',
            encoding="utf-8",
        )
        with patch("macchiato_bot_cli.setup_cli._has_module", return_value=False):
            c_no_litellm = collect_doctor_checks(
                config_path=cfg_path, check_daemon=False
            )
        assert {c.name: c.status for c in c_no_litellm}["llm"] == "FAIL"

        with patch("macchiato_bot_cli.setup_cli._has_module", return_value=True):
            c_no_auth = collect_doctor_checks(config_path=cfg_path, check_daemon=False)
        assert {c.name: c.status for c in c_no_auth}["llm"] == "WARN"

        auth_file.write_text("{}", encoding="utf-8")
        with patch("macchiato_bot_cli.setup_cli._has_module", return_value=True):
            c_ok = collect_doctor_checks(config_path=cfg_path, check_daemon=False)
        assert {c.name: c.status for c in c_ok}["llm"] == "OK"

    @pytest.mark.asyncio
    async def test_doctor_async_and_daemon_only(self, tmp_path: Path, capsys):
        with patch(
            "macchiato_bot_cli.setup_cli._ping_daemon", new=AsyncMock(return_value=True)
        ):
            rc = await run_doctor_async(
                ["--daemon-only", "--socket", str(tmp_path / "s.sock"), "--json"]
            )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert len(out) == 1 and out[0]["name"] == "daemon" and out[0]["status"] == "OK"

        with patch(
            "macchiato_bot_cli.setup_cli._ping_daemon",
            new=AsyncMock(return_value=False),
        ):
            rc_down = await run_doctor_async(
                ["--daemon-only", "--socket", str(tmp_path / "s.sock")]
            )
        assert rc_down == 1

    @pytest.mark.asyncio
    async def test_main_async_subcommand_dispatch(self, tmp_path: Path, capsys):
        # --version
        await cli_module.main_async(["macchiato", "--version"])
        assert "macchiato-bot" in capsys.readouterr().out

        # init
        with pytest.raises(SystemExit) as exc_init:
            await cli_module.main_async(
                [
                    "macchiato",
                    "init",
                    "-y",
                    "--provider",
                    "openai",
                    "--dir",
                    str(tmp_path),
                ]
            )
        assert exc_init.value.code == 0
        assert (tmp_path / "config" / "config.yaml").is_file()

        # doctor
        with patch(
            "macchiato_bot_cli.setup_cli._ping_daemon", new=AsyncMock(return_value=True)
        ):
            with pytest.raises(SystemExit) as exc_doc:
                await cli_module.main_async(
                    [
                        "macchiato",
                        "doctor",
                        "--config",
                        str(tmp_path / "config" / "config.yaml"),
                        "--socket",
                        str(tmp_path / "s.sock"),
                    ]
                )
        assert exc_doc.value.code == 0

    def test_package_version_non_empty(self):
        assert get_package_version()
