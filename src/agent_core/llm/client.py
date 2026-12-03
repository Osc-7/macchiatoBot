"""
LLM 客户端：多 provider 持有者 + 路由器。

LLMClient 不再直接调用厂商 SDK，而是持有一张 name -> BaseProvider 的表，
由 active_name 指向当前主对话 provider。运行时 `/model <name>` 命令切换时，
只修改 active_name，底层连接池常驻，避免重建。

多模态识图固定走 vision_provider（由 config.llm.vision_provider 指定；未指定时
自动挑第一个 capabilities.vision=True 的 provider）。
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from agent_core.config import Config, get_config
from agent_core.llm.capabilities import Capabilities
from agent_core.llm.provider_resolve import resolve_llm_provider_key
from agent_core.llm.providers import (
    AnthropicCompatProvider,
    BaseProvider,
    GeminiNativeProvider,
    OpenAICompatProvider,
)
from agent_core.llm.providers.codex_oauth_provider import CodexOAuthProvider
from agent_core.llm.providers.openai_compat import (
    _strip_thinking_content,
    get_context_window_tokens_for_model,
)
from agent_core.llm.response import LLMResponse, ToolCall, TokenUsage

logger = logging.getLogger(__name__)


def _preview_image_url_for_log(url: str, *, max_len: int = 72) -> str:
    """日志里缩短 data URL / 长 http URL，避免刷屏。"""
    u = url or ""
    if u.startswith("data:"):
        return f"data:<{len(u)} chars>"
    if len(u) > max_len:
        return u[:max_len] + "…"
    return u


def _build_provider_from_entry(
    name: str,
    entry: Any,
    *,
    llm_config: Any,
) -> BaseProvider:
    """从 LLMConfig.ProviderEntry 构造 provider 实例。
    
    根据 entry.protocol 字段选择 provider 类型：
    - "openai" 或未指定：OpenAICompatProvider
    - "anthropic": AnthropicCompatProvider
    - "codex_oauth": CodexOAuthProvider（ChatGPT Plus/Pro 订阅 OAuth）
    """
    caps_src = getattr(entry, "capabilities", None)
    caps = Capabilities(
        vision=getattr(caps_src, "vision", False) if caps_src is not None else False,
        function_calling=(
            getattr(caps_src, "function_calling", True) if caps_src is not None else True
        ),
        parallel_tool_calls=(
            getattr(caps_src, "parallel_tool_calls", True)
            if caps_src is not None
            else True
        ),
        reasoning_content=(
            getattr(caps_src, "reasoning_content", False)
            if caps_src is not None
            else False
        ),
        thinking_tag_inline=(
            getattr(caps_src, "thinking_tag_inline", False)
            if caps_src is not None
            else False
        ),
        context_window=(
            getattr(caps_src, "context_window", None) if caps_src is not None else None
        ),
        file_input_mime_types=tuple(
            str(x).strip().lower()
            for x in (getattr(caps_src, "file_input_mime_types", []) or [])
            if str(x).strip()
        ),
        vendor_files_api=(
            str(getattr(caps_src, "vendor_files_api", "") or "").strip() or None
        ),
    )

    vendor_params = dict(getattr(entry, "vendor_params", {}) or {})
    headers = dict(getattr(entry, "headers", {}) or {})

    entry_temp = getattr(entry, "temperature", None)
    if entry_temp is not None:
        temperature = float(entry_temp)
    else:
        temperature = float(getattr(llm_config, "temperature", 0.7))
    max_tokens = int(getattr(llm_config, "max_tokens", 4096))
    request_timeout_seconds = float(getattr(llm_config, "request_timeout_seconds", 120.0))
    stream = bool(getattr(llm_config, "stream", False))
    
    # 根据 protocol 字段选择 provider 类型
    protocol = getattr(entry, "protocol", None)
    if protocol == "anthropic":
        return AnthropicCompatProvider(
            name=name,
            base_url=str(entry.base_url),
            api_key=str(entry.api_key),
            model=str(entry.model),
            capabilities=caps,
            temperature=temperature,
            max_tokens=max_tokens,
            request_timeout_seconds=request_timeout_seconds,
            stream=stream,
            vendor_params=vendor_params,
            headers=headers,
        )
    elif protocol == "gemini":
        return GeminiNativeProvider(
            name=name,
            base_url=str(entry.base_url),
            api_key=str(entry.api_key),
            model=str(entry.model),
            capabilities=caps,
            temperature=temperature,
            max_tokens=max_tokens,
            request_timeout_seconds=request_timeout_seconds,
            stream=stream,
            vendor_params=vendor_params,
            headers=headers,
        )
    elif protocol == "codex_oauth":
        auth_file = getattr(entry, "auth_file", None)
        if not auth_file:
            raise ValueError(
                f"Provider {name}: codex_oauth protocol 需要 auth_file 字段"
            )
        reasoning_effort = getattr(entry, "reasoning_effort", None) or "medium"
        return CodexOAuthProvider(
            name=name,
            base_url=str(entry.base_url),
            auth_file=str(auth_file),
            model=str(entry.model),
            capabilities=caps,
            temperature=temperature,
            max_tokens=max_tokens,
            request_timeout_seconds=request_timeout_seconds,
            stream=stream,
            vendor_params=vendor_params,
            headers=headers,
            reasoning_effort=reasoning_effort,
        )
    else:
        # 默认使用 OpenAI 兼容协议
        # 注意：配置目录（providers.d）是热加载的，但 provider 类型由进程内代码决定。
        # 若配置写入了当前进程不认识的 protocol（典型场景：刚加入新协议但 daemon 未重启），
        # 会静默回退到 OpenAI 兼容路径，通常表现为上游 404（例如 Gemini 网关只认
        # /v1beta/...，而 OpenAI 兼容层会拼出 /chat/completions）。这里显式告警。
        if protocol and str(protocol).strip().lower() not in {"", "openai"}:
            logger.warning(
                "Provider %s: 未知 protocol=%r，已回退 OpenAI 兼容协议；"
                "若上游返回 404，请确认协议名拼写并重启 daemon 以加载新 provider 代码",
                name,
                protocol,
            )
        return OpenAICompatProvider(
            name=name,
            base_url=str(entry.base_url),
            api_key=str(entry.api_key),
            model=str(entry.model),
            capabilities=caps,
            temperature=temperature,
            max_tokens=max_tokens,
            request_timeout_seconds=request_timeout_seconds,
            stream=stream,
            vendor_params=vendor_params,
            headers=headers,
        )


class LLMClient:
    """
    LLM 客户端路由器。

    用法：
        client = LLMClient(config=cfg)
        await client.chat_with_tools(messages, tools=tools)   # 主 provider
        client.switch_model("qwen")
        await client.chat_with_image(prompt, image_url)       # 走 vision_provider
    """

    def __init__(
        self,
        config: Optional[Config] = None,
        model_override: Optional[str] = None,
    ) -> None:
        self._config = config or get_config()
        self._model_override = model_override
        self._providers: Dict[str, BaseProvider] = {}

        llm_cfg = self._config.llm
        providers_map = getattr(llm_cfg, "providers", {}) or {}
        if not providers_map:
            raise RuntimeError(
                "LLMConfig.providers 为空：请在 config.yaml 中配置至少一个 provider，"
                "或使用老字段 (model/base_url/api_key)，config.py 会自动迁移到 "
                "providers['default']。"
            )

        # provider 名 -> 构造该实例时的目录条目指纹（sync_from_catalog 判断是否需重建）
        self._entry_fingerprints: Dict[str, Any] = {}
        for name, entry in providers_map.items():
            self._providers[str(name)] = _build_provider_from_entry(
                str(name), entry, llm_config=llm_cfg
            )
            self._entry_fingerprints[str(name)] = self._entry_fingerprint(entry)

        active_name = getattr(llm_cfg, "active", None)
        if active_name and active_name in self._providers:
            self._active: str = str(active_name)
        else:
            self._active = next(iter(self._providers.keys()))

        # summary_model 等场景：构造参数 model_override 若为已注册 provider 名（或 label/model slug），
        # 将对话路由到该 provider；否则保留 _model_override 仅用于 .model 属性（chat() 仍走 llm.active）。
        if model_override:
            try:
                ov_key = resolve_llm_provider_key(llm_cfg, model_override)
            except ValueError:
                ov_key = ""
            if ov_key in self._providers:
                self._active = ov_key
                self._model_override = None
                logger.info(
                    "LLMClient 构造：model_override 解析为 provider=%s，作为本客户端的 active",
                    ov_key,
                )

        self._vision_provider_name: Optional[str] = self._resolve_vision_provider(
            getattr(llm_cfg, "vision_provider", None)
        )

        # 登记到进程级目录：/model add、磁盘重载后由 catalog 调用 sync_from_catalog()
        try:
            from agent_core.llm.catalog import get_model_catalog

            get_model_catalog().attach(self)
        except Exception:  # noqa: BLE001
            logger.debug("LLMClient: attach to ModelCatalog failed", exc_info=True)

    # ------------------------------------------------------------------
    # 目录同步 / 运行时注册
    # ------------------------------------------------------------------
    def register_provider(
        self,
        name: str,
        entry: Dict[str, Any],
        *,
        persist: bool = True,
        overwrite: bool = False,
    ) -> Any:
        """运行时注册一条 provider（写入本客户端持有的 ``config.llm.providers`` 并建实例）。

        委托 ``ModelCatalog.register``；catalog 会回调 ``sync_from_catalog()``，
        因此返回时 ``self.providers`` 已含新条目，随后可直接 ``switch_model(name)``。

        Raises:
            ValueError: 同名且未 ``overwrite``，或条目校验失败
        """
        from agent_core.llm.catalog import get_model_catalog

        catalog = get_model_catalog()
        catalog.attach(self)
        pe = catalog.register(
            name,
            entry,
            persist=persist,
            overwrite=overwrite,
            config=self._config,
        )
        # catalog 通知走 weakref 集合；这里再显式同步一次，保证同步语义不依赖 GC 状态
        self.sync_from_catalog()
        return pe

    def sync_from_catalog(self) -> Dict[str, List[str]]:
        """把 ``self._config.llm.providers`` 的增删改同步到 ``self._providers``。

        - 新增：构造 provider 实例
        - 变更（base_url / model / capabilities 等）：重建实例；若为 active 也重建（下一次请求生效）
        - 移除：非 active 的直接删除；active 保留旧实例并 warning，避免正在进行的会话失去模型
        """
        llm_cfg = self._config.llm
        target: Dict[str, Any] = dict(getattr(llm_cfg, "providers", None) or {})
        added: List[str] = []
        changed: List[str] = []
        removed: List[str] = []

        for name, entry in target.items():
            key = str(name)
            existing = self._providers.get(key)
            if existing is None:
                try:
                    self._providers[key] = _build_provider_from_entry(
                        key, entry, llm_config=llm_cfg
                    )
                    self._entry_fingerprints[key] = self._entry_fingerprint(entry)
                    added.append(key)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "LLMClient.sync_from_catalog: build provider %s failed: %s",
                        key,
                        exc,
                    )
                continue
            if self._provider_differs(key, entry):
                try:
                    self._providers[key] = _build_provider_from_entry(
                        key, entry, llm_config=llm_cfg
                    )
                    self._entry_fingerprints[key] = self._entry_fingerprint(entry)
                    changed.append(key)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "LLMClient.sync_from_catalog: rebuild provider %s failed: %s",
                        key,
                        exc,
                    )

        for key in list(self._providers.keys()):
            if key in target:
                continue
            if key == self._active:
                logger.warning(
                    "LLMClient.sync_from_catalog: active provider %s 已从目录移除，"
                    "本会话保留旧实例直至切换",
                    key,
                )
                continue
            self._providers.pop(key, None)
            self._entry_fingerprints.pop(key, None)
            removed.append(key)

        self._vision_provider_name = self._resolve_vision_provider(
            getattr(llm_cfg, "vision_provider", None)
        )
        if added or changed or removed:
            logger.info(
                "LLMClient.sync_from_catalog: added=%s changed=%s removed=%s",
                added,
                changed,
                removed,
            )
        return {"added": added, "changed": changed, "removed": removed}

    @staticmethod
    def _entry_fingerprint(entry: Any) -> Any:
        dump = getattr(entry, "model_dump", None)
        if callable(dump):
            try:
                return dump()
            except Exception:  # noqa: BLE001
                pass
        return repr(entry)

    def _provider_differs(self, key: str, entry: Any) -> bool:
        """已建实例对应的目录条目是否变化（按构造时记录的条目指纹比较）。"""
        prev = self._entry_fingerprints.get(key)
        if prev is None:
            return False
        return prev != self._entry_fingerprint(entry)

    def _resolve_vision_provider(self, configured: Optional[str]) -> Optional[str]:
        """返回用作 chat_with_image 的 provider 名；未显式配置时自动挑首个 vision=True。"""
        if configured and configured in self._providers:
            return str(configured)
        if configured:
            logger.warning(
                "vision_provider=%s 未在 providers 中找到，忽略", configured
            )
        for name, provider in self._providers.items():
            if provider.capabilities.vision:
                return name
        return None

    def _active_provider(self) -> BaseProvider:
        return self._providers[self._active]

    @property
    def active_provider_name(self) -> str:
        return self._active

    @property
    def vision_provider_name(self) -> Optional[str]:
        return self._vision_provider_name

    @property
    def providers(self) -> Dict[str, BaseProvider]:
        return dict(self._providers)

    @property
    def capabilities(self) -> Capabilities:
        """当前 active provider 的能力矩阵。"""
        return self._active_provider().capabilities

    @property
    def supports_native_file_blocks(self) -> bool:
        """
        当前 active provider 是否支持在消息 content 中原生文件块。

        目前仅对 Anthropic Messages 路径启用（document block）。
        OpenAI 兼容 chat.completions 在多数网关并不稳定支持文件块，统一走回退策略。
        """
        return isinstance(self._active_provider(), AnthropicCompatProvider)

    @property
    def model(self) -> str:
        """model_override 优先（用于总结等轻量任务），否则取 active provider 的 model。"""
        return self._model_override or self._active_provider().model

    @property
    def temperature(self) -> float:
        return self._active_provider().temperature

    @property
    def max_tokens(self) -> int:
        return self._active_provider().max_tokens

    @property
    def context_window(self) -> int:
        """上下文窗口 token 数：优先看 active provider 的显式声明，再按模型名启发式。"""
        provider = self._active_provider()
        cw = provider.capabilities.context_window
        if cw is not None:
            return cw
        return get_context_window_tokens_for_model(self.model)

    def switch_model(self, name: str) -> None:
        """
        在会话内切换主对话 provider。不重建底层 HTTP 客户端。

        Args:
            name: provider 注册名、YAML ``label`` 或 ``model``（API ID），见
                ``resolve_llm_provider_key``。
        """
        key = resolve_llm_provider_key(self._config.llm, name)
        if key not in self._providers:
            raise ValueError(
                f"未知 provider: {name}；已注册：{list(self._providers.keys())}"
            )
        self._active = key
        prov_map = getattr(self._config.llm, "providers", None) or {}
        entry = prov_map.get(key)
        base_url = str(getattr(entry, "base_url", "") or "") if entry is not None else ""
        api_model = str(getattr(entry, "model", "") or "") if entry is not None else ""
        logger.info(
            "LLMClient 主 provider 切换到: query=%r -> key=%s api_model=%s base_url=%s",
            name,
            key,
            api_model,
            base_url,
        )

    def list_models(self) -> List[Tuple[str, Capabilities]]:
        """列出所有已注册 provider 的 (name, capabilities)，按注册顺序。"""
        return [(name, p.capabilities) for name, p in self._providers.items()]

    def _clamp_chat_max_tokens(
        self,
        messages: List[Dict[str, Any]],
        system_message: Optional[str],
        max_tokens_override: Optional[int],
    ) -> Optional[int]:
        if max_tokens_override is not None and max_tokens_override > 0:
            return int(max_tokens_override)
        prov = self._active_provider()
        cw = int(getattr(prov.capabilities, "context_window", 0) or 0)
        cfg_max = int(getattr(prov, "max_tokens", 0) or 0)
        if cw <= 0 or cfg_max <= 0:
            return None
        try:
            from agent_core.memory.working_memory import (
                estimate_messages_tokens,
                estimate_tokens,
            )

            est = estimate_tokens(system_message or "") + estimate_messages_tokens(
                messages or []
            )
        except Exception:
            return None
        budget = max(256, cw - est - 1024)
        if budget < cfg_max:
            return budget
        return None

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        system_message: Optional[str] = None,
        max_tokens_override: Optional[int] = None,
    ) -> LLMResponse:
        """不带工具的基础对话，走当前 active provider（自动按 context_window 收紧 max_tokens）。"""
        eff = self._clamp_chat_max_tokens(messages, system_message, max_tokens_override)
        if eff is not None:
            return await self._active_provider().chat(
                messages=messages,
                system_message=system_message,
                max_tokens_override=eff,
            )
        return await self._active_provider().chat(
            messages=messages, system_message=system_message
        )

    async def chat_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        system_message: Optional[str] = None,
        tool_choice: str = "auto",
        on_content_delta: Optional[Callable[[str], Any]] = None,
        on_reasoning_delta: Optional[Callable[[str], Any]] = None,
        max_tokens_override: Optional[int] = None,
    ) -> LLMResponse:
        """
        支持工具调用的对话，走当前 active provider。

        ``max_tokens_override`` 转发给 provider，覆盖构造期固定的 ``max_tokens``，
        供 AgentCore 按当前 prompt 大小动态收紧 completion 预算。
        """
        return await self._active_provider().chat_with_tools(
            messages=messages,
            tools=tools,
            system_message=system_message,
            tool_choice=tool_choice,
            on_content_delta=on_content_delta,
            on_reasoning_delta=on_reasoning_delta,
            max_tokens_override=max_tokens_override,
        )

    async def chat_with_image(
        self,
        prompt: str,
        image_url: str,
        system_message: Optional[str] = None,
        model_override: Optional[str] = None,
        provider_name: Optional[str] = None,
    ) -> LLMResponse:
        """
        多模态识图：默认走 vision_provider；可通过 provider_name 显式指定。

        Args:
            provider_name: 若指定则强制使用该 provider；否则用 vision_provider；
                           若都缺省，退回 active provider。
        """
        chosen = provider_name or self._vision_provider_name or self._active
        if chosen not in self._providers:
            raise ValueError(f"未知 provider: {chosen}")
        provider = self._providers[chosen]
        eff_model = model_override or provider.model
        logger.info(
            "LLMClient chat_with_image: provider=%s model=%s image=%s",
            chosen,
            eff_model,
            _preview_image_url_for_log(image_url),
        )
        return await provider.chat_with_image(
            prompt=prompt,
            image_url=image_url,
            system_message=system_message,
            model_override=model_override,
        )

    async def close(self) -> None:
        """关闭所有 provider 的底层连接。"""
        for provider in self._providers.values():
            try:
                await provider.close()
            except Exception:
                logger.exception("关闭 provider %s 失败", provider.name)


__all__ = [
    "LLMClient",
    "LLMResponse",
    "ToolCall",
    "TokenUsage",
    "Capabilities",
    "get_context_window_tokens_for_model",
    "_strip_thinking_content",
]
