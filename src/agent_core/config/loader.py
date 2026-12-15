"""配置文件查找、加载、环境变量展开与运行时 provider 持久化。"""

import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from .llm import LLMConfig
from .runtime import Config

logger = logging.getLogger(__name__)

RUNTIME_PROVIDERS_FILENAME = "_runtime.yaml"
_ENV_PATTERN = re.compile(r"\$\{([^}]+)\}")
_MCP_ENV_PATTERN = re.compile(r"\$\{(?:env:)?([^}]+)\}")

_config: Optional[Config] = None


def _project_root() -> Path:
    """推导仓库根目录（兼容单测对 ``agent_core.config.__file__`` 的 monkeypatch）。"""
    pkg_mod = sys.modules.get("agent_core.config")
    pkg_file = getattr(pkg_mod, "__file__", None) if pkg_mod is not None else None
    if pkg_file:
        p = Path(pkg_file).resolve()
        # 若为包 __init__.py（src/agent_core/config/__init__.py）上溯 3 级；
        # 若单测将 __file__ 设为伪造的 src/agent_core/config.py 则上溯 2 级。
        if p.name == "__init__.py" and len(p.parents) > 3:
            return p.parents[3]
        if len(p.parents) > 2:
            return p.parents[2]
    return Path(__file__).resolve().parents[3]


def _resolve_llm_rel_path(rel: str, config_path: Path) -> Optional[Path]:
    """将相对主配置文件目录的 LLM 路径解析为绝对 Path。"""
    rel_s = str(rel).strip()
    while rel_s.startswith("./"):
        rel_s = rel_s[2:]
    if not rel_s:
        return None
    p = Path(rel_s)
    if p.is_absolute():
        return p
    return config_path.resolve().parent / rel_s


def resolve_llm_providers_dir(rel: str, config_path: Path) -> Optional[Path]:
    """解析 ``providers_dir`` 目录路径，不存在返回 ``None``。"""
    cand = _resolve_llm_rel_path(rel, config_path)
    if cand is None:
        return None
    try:
        resolved = cand.resolve()
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def expand_env_vars_in_providers(providers_map: Any) -> None:
    """递归把 ``providers`` map 中的 ``${ENV_VAR}`` 替换为环境变量值。"""
    if not isinstance(providers_map, dict):
        return

    def _replace(value: Any) -> Any:
        if isinstance(value, str):
            return _ENV_PATTERN.sub(
                lambda m: os.environ.get(m.group(1), m.group(0)), value
            )
        if isinstance(value, dict):
            return {k: _replace(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_replace(v) for v in value]
        return value

    for name, entry in list(providers_map.items()):
        if isinstance(entry, dict):
            providers_map[name] = _replace(entry)


def _expand_env_vars(obj: Any) -> Any:
    """递归替换字符串中的 ``${ENV_VAR}`` 或 ``${env:ENV_VAR}``；未定义的变量原样保留。"""
    if isinstance(obj, str):
        return _MCP_ENV_PATTERN.sub(
            lambda m: os.environ.get(m.group(1), m.group(0)), obj
        )
    if isinstance(obj, list):
        return [_expand_env_vars(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _expand_env_vars(v) for k, v in obj.items()}
    return obj


def _merge_llm_provider_files(raw_config: dict, config_path: Path) -> None:
    """将 ``providers_dir`` 中的片段合并进 ``llm.providers``。

    合并顺序：内联 ``llm.providers`` -> ``providers_dir``（按文件名排序），同名以后者为准。
    """
    llm = raw_config.get("llm")
    if not isinstance(llm, dict):
        return

    merged: Dict[str, Any] = {}
    existing = llm.get("providers")
    if isinstance(existing, dict):
        merged.update(existing)

    def _load_fragment(path: Path) -> Optional[Dict[str, Any]]:
        if not path.is_file():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                frag = yaml.safe_load(f)
        except Exception as exc:
            logger.warning("读取 provider 片段失败 %s: %s", path, exc)
            return None
        if frag is None:
            return {}
        if (
            isinstance(frag, dict)
            and "providers" in frag
            and isinstance(frag["providers"], dict)
        ):
            return dict(frag["providers"])
        if isinstance(frag, dict):
            return dict(frag)
        logger.warning("provider 片段顶层应为 dict 或含 providers: %s", path)
        return None

    providers_dir = llm.get("providers_dir")
    if providers_dir:
        dir_s = str(providers_dir).strip()
        if dir_s:
            dir_path = resolve_llm_providers_dir(dir_s, config_path)
            if dir_path is not None:
                paths = sorted(dir_path.glob("*.yaml")) + sorted(dir_path.glob("*.yml"))
                for path in paths:
                    frag = _load_fragment(path)
                    if frag:
                        merged.update(frag)
            else:
                logger.warning("llm.providers_dir 未找到目录: %s", dir_s)

    llm["providers"] = merged


def user_config_dir() -> Path:
    """返回用户级 XDG 配置目录（如 ``~/.config/macchiato``）。"""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "macchiato"
    return Path.home() / ".config" / "macchiato"


def find_config_file() -> Path:
    """查找主配置文件。

    查找顺序：
    1. 环境变量 ``MACCHIATO_CONFIG``（显式指定时若文件不存在直接报错）
    2. ``<cwd>/config/config.yaml``
    3. ``<repo_root>/config/config.yaml``
    4. ``~/.config/macchiato/config.yaml``（尊重 ``XDG_CONFIG_HOME``）
    """
    env_override = os.environ.get("MACCHIATO_CONFIG", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        if p.is_file():
            return p
        raise FileNotFoundError(f"环境变量 MACCHIATO_CONFIG 指向的配置文件不存在: {p}")

    candidates = [
        Path.cwd() / "config" / "config.yaml",
        _project_root() / "config" / "config.yaml",
        user_config_dir() / "config.yaml",
    ]
    for path in candidates:
        if path.is_file():
            return path

    raise FileNotFoundError(
        "未找到主配置文件。可运行 `macchiato init` 快速生成配置，"
        "或复制 config/config.example.yaml 为 config/config.yaml 后填写，"
        "也可通过 MACCHIATO_CONFIG 指定配置文件路径。"
    )


def _load_dotenv_candidates(config_path: Optional[Path] = None) -> None:
    """加载第一个匹配的 `.env` 文件（不覆盖已存在的进程环境变量）。

    查找优先级（始终一致，命中首个即停止，避免跨项目 `.env` 静默串读）：
    1. 配置文件同目录 `.env`（例如 `~/.config/macchiato/.env`）
    2. 若配置文件位于 `config/` 子目录，则检查其上级目录 `.env`（例如 `<repo>/.env`）
    3. 当前工作目录 `.env`
    4. 仓库根目录 `.env`
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return

    bases: list[Path] = []
    if config_path is not None:
        resolved = Path(config_path).resolve()
        bases.append(resolved.parent)
        if resolved.parent.name == "config":
            bases.append(resolved.parent.parent)
    bases.extend([Path.cwd(), _project_root()])

    seen: set[Path] = set()
    for base in bases:
        env_file = base / ".env"
        if env_file in seen:
            continue
        seen.add(env_file)
        if env_file.is_file():
            load_dotenv(env_file, override=False)
            break


def load_config(config_path: Optional[Path] = None) -> Config:
    """加载并严格校验主配置文件（``extra="forbid"``）。"""
    if config_path is None:
        config_path = find_config_file()

    config_path = Path(config_path)
    if not config_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")

    _load_dotenv_candidates(config_path)

    with open(config_path, "r", encoding="utf-8") as f:
        raw_config = yaml.safe_load(f)

    if raw_config is None:
        raise ValueError(f"配置文件为空: {config_path}")
    if not isinstance(raw_config, dict):
        raise ValueError(f"配置文件顶层必须为映射: {config_path}")

    _merge_llm_provider_files(raw_config, config_path)
    # 全量 ${ENV_VAR} / ${env:ENV_VAR} 展开（含 providers.d 片段、MCP、飞书、水源等任意字段）
    raw_config = _expand_env_vars(raw_config)

    # Canvas 环境变量覆盖
    env_canvas_api_key = os.environ.get("CANVAS_API_KEY")
    env_canvas_base_url = os.environ.get("CANVAS_BASE_URL")
    if env_canvas_api_key or env_canvas_base_url:
        canvas_raw = raw_config.setdefault("canvas", {})
        if isinstance(canvas_raw, dict):
            if env_canvas_api_key:
                canvas_raw["api_key"] = env_canvas_api_key
            if env_canvas_base_url:
                canvas_raw["base_url"] = env_canvas_base_url

    # 飞书环境变量覆盖
    feishu_env_map = (
        ("FEISHU_APP_ID", "app_id"),
        ("FEISHU_APP_SECRET", "app_secret"),
        ("FEISHU_VERIFICATION_TOKEN", "verification_token"),
        ("FEISHU_ENCRYPT_KEY", "encrypt_key"),
        ("FEISHU_AUTOMATION_CHAT_ID", "automation_activity_chat_id"),
    )
    feishu_overrides = {
        field: val
        for env_key, field in feishu_env_map
        if (val := os.environ.get(env_key))
    }
    if feishu_overrides:
        feishu_raw = raw_config.setdefault("feishu", {})
        if isinstance(feishu_raw, dict):
            feishu_raw.update(feishu_overrides)

    cfg = Config(**raw_config)

    # 回填 Canvas 环境变量，供 CanvasConfig.from_env 复用
    try:
        canvas_cfg = cfg.canvas
        if canvas_cfg and canvas_cfg.api_key and not os.environ.get("CANVAS_API_KEY"):
            os.environ["CANVAS_API_KEY"] = canvas_cfg.api_key
        if canvas_cfg and canvas_cfg.base_url and not os.environ.get("CANVAS_BASE_URL"):
            os.environ["CANVAS_BASE_URL"] = canvas_cfg.base_url
    except Exception:
        pass

    # 统一进程级时区到 time.timezone（默认 Asia/Shanghai）
    try:
        import time as _time

        os.environ["TZ"] = cfg.time.timezone
        if hasattr(_time, "tzset"):
            _time.tzset()
    except Exception:
        pass

    return cfg


def get_config() -> Config:
    """获取全局配置实例（延迟加载）。"""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reset_config() -> None:
    """重置全局配置实例（用于测试）。"""
    global _config
    _config = None


def resolve_runtime_providers_path(config_path: Optional[Path] = None) -> Path:
    """返回运行时注册 provider 的持久化文件 ``<providers_dir>/_runtime.yaml``。"""
    cfg_path = Path(config_path) if config_path is not None else find_config_file()
    cfg_path = cfg_path.resolve()

    providers_dir_raw: Optional[str] = None
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        llm_raw = raw.get("llm") if isinstance(raw, dict) else None
        if isinstance(llm_raw, dict):
            pd = llm_raw.get("providers_dir")
            if pd:
                providers_dir_raw = str(pd).strip() or None
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "resolve_runtime_providers_path: read %s failed: %s", cfg_path, exc
        )

    if providers_dir_raw:
        resolved = resolve_llm_providers_dir(providers_dir_raw, cfg_path)
        if resolved is None:
            cand = _resolve_llm_rel_path(providers_dir_raw, cfg_path)
            resolved = cand.resolve() if cand is not None else None
        if resolved is not None:
            return resolved / RUNTIME_PROVIDERS_FILENAME

    return (
        cfg_path.parent / "llm" / "providers.d" / RUNTIME_PROVIDERS_FILENAME
    ).resolve()


def persist_runtime_provider(
    name: str,
    entry: Dict[str, Any],
    *,
    config_path: Optional[Path] = None,
) -> Path:
    """把一条 provider 条目 upsert 进 ``_runtime.yaml``（原子写回）。"""
    key = str(name or "").strip()
    if not key:
        raise ValueError("provider 名不能为空")
    if not isinstance(entry, dict):
        raise ValueError("provider 条目必须是 dict")

    path = resolve_runtime_providers_path(config_path)
    existing: Dict[str, Any] = {}
    if path.is_file():
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            if isinstance(loaded, dict):
                if "providers" in loaded and isinstance(loaded["providers"], dict):
                    existing = dict(loaded["providers"])
                else:
                    existing = {
                        str(k): v for k, v in loaded.items() if isinstance(v, dict)
                    }
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist_runtime_provider: read %s failed: %s", path, exc)

    existing[key] = dict(entry)

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        "# 由 /model add 运行时注册生成；可手工编辑，daemon 会在目录刷新时重新加载。\n"
        + yaml.safe_dump(
            existing, allow_unicode=True, sort_keys=False, default_flow_style=False
        ),
        encoding="utf-8",
    )
    tmp.replace(path)
    return path


def load_llm_catalog_snapshot(config_path: Optional[Path] = None) -> LLMConfig:
    """重新解析磁盘配置，只返回 ``llm`` 段，不触碰全局 ``get_config()`` 单例。"""
    return load_config(config_path).llm
