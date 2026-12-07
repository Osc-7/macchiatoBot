"""LLM 与多模态配置模型。"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import Field, model_validator

from .base import StrictConfigModel


class CapabilitiesModel(StrictConfigModel):
    """单个 LLM provider 的能力矩阵（Pydantic 版；运行期对应 llm.capabilities.Capabilities）。"""

    vision: bool = Field(
        default=False,
        description="是否支持 image_url / video_url 内容项（直接识图）",
    )
    function_calling: bool = Field(
        default=True,
        description="是否支持 OpenAI function calling（tools + tool_choice）",
    )
    parallel_tool_calls: bool = Field(
        default=True,
        description="是否支持单次响应返回多个 tool_calls",
    )
    reasoning_content: bool = Field(
        default=False,
        description="是否在 message 上独立返回 reasoning_content（GLM/Kimi 等）",
    )
    thinking_tag_inline: bool = Field(
        default=False,
        description="模型是否会在 content 中输出 <think>...</think>（Qwen 深度思考等）",
    )
    context_window: Optional[int] = Field(
        default=None,
        ge=1,
        description="模型上下文窗口（token）；未设置则按模型名启发式推断",
    )
    file_input_mime_types: List[str] = Field(
        default_factory=list,
        description="模型原生支持的输入文件 MIME 列表；空表示不支持直接文件输入",
    )
    vendor_files_api: Optional[str] = Field(
        default=None,
        description="厂商 Files API 标识（如 kimi）；启用后图片/视频可走 upload + ms:// 引用",
    )


class PricingTierConfig(StrictConfigModel):
    """按单次 prompt token 数分档的价格（每百万 token，币种见 ModelPricingConfig）。"""

    input_token_limit: int = Field(..., ge=0, description="该档适用的输入 token 上限")
    input_per_million: float = Field(..., ge=0, description="输入 token 单价/百万")
    output_per_million: float = Field(..., ge=0, description="输出 token 单价/百万")


class ModelPricingConfig(StrictConfigModel):
    """模型价格表项。

    支持两类计费：
    - 普通输入/输出单价：input_per_million + output_per_million
    - DeepSeek 等缓存分桶：input_cache_hit_per_million + input_cache_miss_per_million + output_per_million

    所有价格最终会乘以 ``cny_per_currency_unit`` 转为人民币，用于现有 ``cost_yuan`` 展示。
    """

    currency: str = Field(default="CNY", description="价格币种，仅作说明")
    cny_per_currency_unit: float = Field(
        default=1.0,
        ge=0,
        description="该币种到人民币的换算；CNY 保持 1，USD 可按本地预算口径填写",
    )
    input_per_million: Optional[float] = Field(
        default=None,
        ge=0,
        description="普通输入 token 单价/百万；无 cache 字段时使用",
    )
    output_per_million: Optional[float] = Field(
        default=None,
        ge=0,
        description="输出 token 单价/百万",
    )
    input_cache_hit_per_million: Optional[float] = Field(
        default=None,
        ge=0,
        description="输入缓存命中 token 单价/百万",
    )
    input_cache_miss_per_million: Optional[float] = Field(
        default=None,
        ge=0,
        description="输入缓存未命中 token 单价/百万",
    )
    tiers: List[PricingTierConfig] = Field(
        default_factory=list,
        description="阶梯价；非空时优先于普通输入单价，cache 分桶不参与阶梯价",
    )


class ProviderEntry(StrictConfigModel):
    """
    一个 LLM provider 的完整连接与能力声明。

    对应 config.yaml 里 llm.providers.<name> 的一段。运行期由
    agent_core.llm.client.LLMClient 构造为 OpenAICompatProvider、
    AnthropicCompatProvider 或 CodexOAuthProvider。
    """

    base_url: str = Field(..., description="API base URL")
    api_key: str = Field(
        default="",
        description="API 密钥（可用 ${ENV} 形式引用环境变量）；codex_oauth 协议下可为空",
    )
    model: str = Field(
        ...,
        description="厂商 API 请求的模型 ID（标准名，如 kimi-k2.5、gpt-4o）",
    )
    protocol: Optional[str] = Field(
        default=None,
        description="API 协议类型：'openai'（默认）、'anthropic'、'gemini' 或 'codex_oauth'",
    )
    auth_file: Optional[str] = Field(
        default=None,
        description="仅 codex_oauth 协议：OAuth token 存储文件路径，如 ./data/oauth/chatgpt-plus.json",
    )
    reasoning_effort: Optional[str] = Field(
        default=None,
        description="仅 codex_oauth 协议：GPT-5.5 推理档位（none|low|medium|high|xhigh），默认 medium",
    )
    label: Optional[str] = Field(
        default=None,
        description="可选展示名；/model 切换时可按 label 输入（见 resolve_llm_provider_key），不参与 API 请求",
    )
    vendor_params: Dict[str, Any] = Field(
        default_factory=dict,
        description="厂商扩展参数，原样作为 SDK 的 extra_body 下发",
    )
    headers: Dict[str, str] = Field(
        default_factory=dict,
        description="自定义 HTTP headers（如 User-Agent 等）",
    )
    capabilities: CapabilitiesModel = Field(
        default_factory=CapabilitiesModel,
        description="provider 能力声明；agent 会据此决定是否暴露 recognize_image、是否塞图片等",
    )
    temperature: Optional[float] = Field(
        default=None,
        ge=0,
        le=2,
        description="覆盖全局 llm.temperature；未设置时使用 llm.temperature（部分厂商模型仅允许固定值如 1）",
    )
    pricing: Optional[ModelPricingConfig] = Field(
        default=None,
        description="该 provider/model 的价格表（每百万 token）；跟随 provider 片段维护",
    )


class LLMConfig(StrictConfigModel):
    """LLM 配置：通过 ``providers`` 映射与 ``active`` / ``vision_provider`` 声明模型目录。"""

    summary_model: Optional[str] = Field(
        default=None,
        description="用于总结/提炼的轻量模型；为空则复用当前 active provider 的模型",
    )
    temperature: float = Field(default=0.7, ge=0, le=2, description="生成温度")
    max_tokens: int = Field(default=4096, ge=1, description="最大 token 数")
    request_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        description="LLM 请求超时（秒）",
    )
    stream: bool = Field(
        default=False,
        description="是否使用流式输出（推荐在思考模式下开启）",
    )

    providers: Dict[str, ProviderEntry] = Field(
        default_factory=dict,
        description=(
            "LLM provider 映射表（name -> ProviderEntry）。支持同时声明多家/多模型，"
            "运行时通过 /model <name> 切换主对话 provider。"
        ),
    )
    active: Optional[str] = Field(
        default=None,
        description="默认主对话 provider 名；未指定时取 providers 的第一个 key",
    )
    vision_provider: Optional[str] = Field(
        default=None,
        description=(
            "recognize_image 工具使用的 vision provider 名；未指定时自动挑第一个 "
            "capabilities.vision=True 的 provider。"
        ),
    )
    frontend_providers: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "按前端/渠道指定主对话 provider（例如 shuiyuan: qwen_3.5_plus）。"
            "当 AgentCore 的 source 匹配 key 时，自动将该 provider 作为本会话 active，"
            "覆盖全局 llm.active。"
        ),
    )
    provider_include: List[str] = Field(
        default_factory=list,
        description=(
            "YAML 路径列表（相对主配置文件目录）。每个文件为 "
            "`provider 名 -> ProviderEntry` 或顶层 `providers:`。"
            "按顺序合并进 llm.providers，先于 providers_dir 合并，同名以后者为准。"
        ),
    )
    providers_dir: Optional[str] = Field(
        default=None,
        description=(
            "目录路径（解析规则同 provider_include）；合并目录内全部 *.yaml / *.yml"
            "（按文件名排序），同名 provider 以后加载的文件为准。"
        ),
    )
    catalog_watch_seconds: float = Field(
        default=30.0,
        ge=0,
        description=(
            "daemon 轮询模型目录文件（config.yaml / providers_dir / provider_include / _runtime.yaml）"
            "mtime 的间隔（秒）；变化时自动重载 llm.providers 并同步到存活 Core。0 关闭。"
        ),
    )

    @model_validator(mode="after")
    def _require_providers(self) -> "LLMConfig":
        if not self.providers:
            raise ValueError("LLMConfig 必须提供非空的 providers 映射。")
        return self


class MultimodalConfig(StrictConfigModel):
    """多模态（识图）配置。

    现在推荐的用法是：
    - 使用 attach_media 工具声明需要在下一轮对话中附带的图片/视频
    - 由运行时在下一次 LLM 调用前，将这些媒体编码为多模态 messages 的一部分，
      让当前主模型在同一条推理链中同时理解文字与图像/视频内容。
    """

    enabled: bool = Field(
        default=False,
        description="是否启用多模态识图工具",
    )
