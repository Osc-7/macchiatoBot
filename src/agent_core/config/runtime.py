"""核心运行时、权限、多 Agent 与根 Config 模型。"""

from typing import Dict, List, Literal, Optional

from pydantic import Field

from .automation import AutomationConfig, PlanningConfig, TimeConfig
from .base import StrictConfigModel
from .channels import FeishuConfig, ShuiyuanConfig
from .integrations import CanvasIntegrationConfig, MCPConfig, SjtuJwConfig
from .llm import LLMConfig
from .memory import MemoryConfig
from .tools import CommandToolsConfig, FileToolsConfig, SkillsConfig, ToolsConfig


class AgentConfig(StrictConfigModel):
    """Agent 配置"""

    max_iterations: int = Field(
        default=300,
        ge=1,
        description="最大工具调用迭代次数（10 会让多步任务中途被截断）",
    )
    session_expired_seconds: int = Field(
        default=14400,
        ge=60,
        description=(
            "会话空闲 TTL（秒）：Kernel TTL 扫描在 (now - last_active) 超过该值时 evict Core；"
            "守护进程重启后也用它判断 checkpoint 能否被拉回进程池"
        ),
    )
    subagent_max_seconds: int = Field(
        default=900,
        ge=1,
        description="子 Agent 单次运行最大时长（秒），超时后强制终止",
    )
    subagent_max_tokens: Optional[int] = Field(
        default=500_000,
        ge=1,
        description="子 Agent 单次运行累计 token 上限，超限后强制结束；None 表示不限制",
    )
    subagent_max_iterations: int = Field(
        default=100,
        ge=1,
        description="子 Agent 默认最大迭代次数（工具未传 max_iterations 时使用）",
    )
    subagent_max_context_tokens: Optional[int] = Field(
        default=None,
        description="子 Agent 上下文压缩阈值（profile.max_context_tokens）；None 表示不设 profile 层上限，仅受 working memory 约束",
    )
    p2p_reply_timeout_seconds: int = Field(
        default=300,
        ge=1,
        description="send_message_to_agent(require_reply=True) 阻塞等待对方 reply_to_message 的最长秒数，超时则工具失败",
    )
    subagent_wait_timeout_seconds: int = Field(
        default=300,
        ge=1,
        description="wait_subagent / wait_for_agent_message 默认最长阻塞等待秒数",
    )
    list_agents_allow_namespace_for_subagent: bool = Field(
        default=False,
        description="mode=sub 时是否允许 list_agents(scope=namespace) 查看同命名空间会话；默认仅 my_children/siblings",
    )
    working_set_size: int = Field(
        default=30,
        ge=0,
        description="工具工作集大小（search_tools 将命中的工具加入该 LRU 集合）",
    )
    goal_auto_continue: bool = Field(
        default=True,
        description="模型准备结束本轮且仍有活跃 Agent 目标时，注入目标自检消息",
    )
    goal_auto_continue_max_nudges: Optional[int] = Field(
        default=None,
        ge=1,
        description="单轮内目标自检注入上限；None 表示与 max_iterations 相同",
    )
    turn_timeout_seconds: float = Field(
        default=3600.0,
        ge=0,
        description="单轮 turn IPC 执行超时（秒）；<= 0 表示不设超时。",
    )
    frontend_ipc_timeout_seconds: float = Field(
        default=1800.0,
        gt=0,
        description=(
            "飞书网关 / 水源 connector 与 automation daemon 之间 Unix socket 流式 IPC 的单次读超时（秒）。"
            "每次等待下一行 JSON（含长工具执行期间无输出）不得超过此时长；与 llm.request_timeout_seconds 无关。"
        ),
    )


class LoggingConfig(StrictConfigModel):
    """日志配置"""

    session_log_dir: str = Field(
        default="./logs/sessions",
        description="Session 日志目录",
    )
    enable_detailed_log: bool = Field(
        default=False,
        description="是否记录完整 prompt",
    )
    max_system_prompt_log_len: int = Field(
        default=2000,
        ge=0,
        description="详细模式下 system prompt 截断长度",
    )


class ErrorReportingConfig(StrictConfigModel):
    """运行时/LLM 错误上报与兜底回复配置。"""

    enabled: bool = Field(
        default=True,
        description="是否启用错误上报（推送到 owner 飞书）。",
    )
    notify_chat_id: Optional[str] = Field(
        default=None,
        description=(
            "错误通知接收的飞书 chat_id；为空时回退到 "
            "feishu.automation_activity_chat_id。"
        ),
    )
    dedupe_seconds: float = Field(
        default=300.0,
        gt=0,
        description="同类错误（同渠道+同类型+同 provider，不按会话拆）的推送限流窗口（秒）。",
    )
    public_fallback_enabled: bool = Field(
        default=True,
        description=(
            "公共渠道（水源论坛）在重试仍失败后是否发送兜底回复；"
            "文案不含 provider、状态码等内部细节。"
        ),
    )


class PermissionsConfig(StrictConfigModel):
    """越界动作的审批者。"""

    approvals_reviewer: Literal["user", "auto_review"] = Field(
        default="user",
        description=(
            "越界审批由谁决定：user 等待人类；"
            "auto_review 由内核做一次不带工具的 LLM 审查"
        ),
    )
    auto_review_timeout_seconds: float = Field(
        default=8.0,
        gt=0,
        le=60,
        description="单次审查补全的超时秒数。超时则动作不执行，且不记为安全拒绝",
    )
    auto_review_max_tokens: int = Field(
        default=256,
        ge=32,
        le=1024,
        description="审查补全的输出 token 上限",
    )
    auto_review_provider: Optional[str] = Field(
        default=None,
        description=(
            "审查专用 provider 名；为空时回退到 llm.active（审查调用会关闭思考）。"
            "建议使用不开启思考的快速模型"
        ),
    )


class ACPAgentConfig(StrictConfigModel):
    """外部 Zed ACP (Agent Client Protocol) Coding Agent 出站配置。"""

    command: List[str] = Field(
        default_factory=list,
        description="启动 ACP Agent 的可执行命令与参数，如 ['npx', '-y', '@zed-industries/claude-code-acp']",
    )
    description: str = Field(
        default="",
        description="供父 Agent 在 list_agents 中识别该外部 Agent 能力的描述",
    )
    default_cwd: Optional[str] = Field(
        default=None,
        description="默认工作目录；为空时沿用调用方 Owner 的工作区目录",
    )
    remote_login: Optional[str] = Field(
        default=None,
        description=(
            "非空时通过该 login 的 macchiato-remote worker 托管 ACP 子进程"
            "（command / default_cwd 均为远端机器上的路径；worker 需 protocol>=6）"
        ),
    )
    env: Dict[str, str] = Field(
        default_factory=dict,
        description="传给子进程的额外环境变量，支持 ${ENV_VAR} 占位符展开",
    )
    auth_method_id: Optional[str] = Field(
        default=None,
        description="可选：ACP initialize 返回需要认证时传给 authenticate 的 methodId",
    )
    permission_policy: Literal["broker", "auto_approve", "deny"] = Field(
        default="broker",
        description="收到 ACP session/request_permission 时的处理策略：broker（桥接人工审批/自动审查）| auto_approve | deny",
    )
    default_access_mode: Optional[Literal["read_only", "workspace_write", "full"]] = Field(
        default=None,
        description="可选默认访问模式：read_only（硬禁用写/删/改）| workspace_write | full",
    )
    idle_timeout_seconds: int = Field(
        default=300,
        ge=10,
        description="ACP 会话多轮复用保活时间（秒），超时后优雅回收子进程",
    )
    timeout_seconds: int = Field(
        default=600,
        ge=5,
        description="单次 session/prompt 最大等待秒数",
    )
    allowed_roles: List[str] = Field(
        default_factory=lambda: ["admin"],
        description="允许调用该 ACP Agent 的 Principal 角色列表（默认仅 admin）",
    )
    enabled: bool = Field(default=True, description="是否启用该 ACP Agent")


class A2AAgentConfig(StrictConfigModel):
    """外部 Linux Foundation A2A (Agent2Agent) 远端 Agent 出站配置。"""

    url: str = Field(
        ...,
        description="远端 A2A Agent 基础 URL（用于拉取 /.well-known/agent-card.json 及 JSON-RPC 调用）",
    )
    description: str = Field(
        default="",
        description="本地补充描述（若 AgentCard 已拉取，将与 AgentCard description/skills 合并展示）",
    )
    auth_type: Literal["none", "bearer", "header"] = Field(
        default="none",
        description="出站认证方式：none | bearer | header",
    )
    auth_token: Optional[str] = Field(
        default=None,
        description="出站认证凭据，支持 ${ENV_VAR} 展开",
    )
    auth_header: str = Field(
        default="Authorization",
        description="auth_type=header 时使用的 HTTP 请求头名称（如 X-API-Key）",
    )
    streaming: bool = Field(
        default=True,
        description="是否优先使用 message/stream（SSE）；若 AgentCard 不支持则自动回退 message/send + tasks/get 轮询",
    )
    timeout_seconds: int = Field(
        default=600,
        ge=5,
        description="单次远端 A2A 任务最大等待秒数",
    )
    card_cache_seconds: int = Field(
        default=300,
        ge=0,
        description="AgentCard 内存缓存 TTL（秒）",
    )
    allowed_roles: List[str] = Field(
        default_factory=lambda: ["admin"],
        description="允许调用该 A2A Agent 的 Principal 角色列表（默认仅 admin）",
    )
    enabled: bool = Field(default=True, description="是否启用该 A2A Agent")


class MultiAgentConfig(StrictConfigModel):
    """多 Agent 编排与外部 ACP / A2A 出站 Agent 配置。"""

    acp_agents: Dict[str, ACPAgentConfig] = Field(
        default_factory=dict,
        description="已注册的外部 Zed ACP Coding Agent 映射（agent_name -> ACPAgentConfig）",
    )
    a2a_agents: Dict[str, A2AAgentConfig] = Field(
        default_factory=dict,
        description="已注册的外部 Linux Foundation A2A 远端 Agent 映射（agent_name -> A2AAgentConfig）",
    )


class Config(StrictConfigModel):
    """应用配置"""

    error_reporting: ErrorReportingConfig = Field(
        default_factory=ErrorReportingConfig,
        description="运行时错误上报与兜底回复配置",
    )
    llm: LLMConfig
    canvas: CanvasIntegrationConfig = Field(
        default_factory=CanvasIntegrationConfig,
        description="Canvas 集成配置",
    )
    time: TimeConfig = Field(default_factory=TimeConfig)
    planning: PlanningConfig = Field(
        default_factory=PlanningConfig,
        description="任务规划配置",
    )
    agent: AgentConfig = Field(default_factory=AgentConfig)
    multi_agent: MultiAgentConfig = Field(
        default_factory=MultiAgentConfig,
        description="多 Agent 编排与外部 ACP / A2A 出站 Agent 配置",
    )
    permissions: PermissionsConfig = Field(
        default_factory=PermissionsConfig,
        description="越界审批：人类确认或内核 auto-review",
    )
    tools: ToolsConfig = Field(
        default_factory=ToolsConfig,
        description="工具模板与初始暴露配置",
    )
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    file_tools: FileToolsConfig = Field(
        default_factory=FileToolsConfig,
        description="文件读写工具配置",
    )
    command_tools: CommandToolsConfig = Field(
        default_factory=CommandToolsConfig,
        description="命令执行工具配置",
    )
    mcp: MCPConfig = Field(
        default_factory=MCPConfig,
        description="MCP 客户端配置",
    )
    memory: MemoryConfig = Field(
        default_factory=MemoryConfig,
        description="记忆系统配置",
    )
    skills: SkillsConfig = Field(
        default_factory=SkillsConfig,
        description="可选技能配置（load/unload）",
    )
    sjtu_jw: SjtuJwConfig = Field(
        default_factory=SjtuJwConfig,
        description="上海交通大学教学信息服务网课表同步配置",
    )
    shuiyuan: ShuiyuanConfig = Field(
        default_factory=ShuiyuanConfig,
        description="水源社区（Discourse）配置，用于 Agent 访问水源社区",
    )
    # 注意：当前 automation.jobs 只作为高层声明入口，
    # 实际调度仍以 data/automation/job_definitions.json 为准。
    automation: AutomationConfig = Field(
        default_factory=AutomationConfig,
        description="自动化定时任务配置（声明式配置 job_definitions）。",
    )
    feishu: FeishuConfig = Field(
        default_factory=FeishuConfig,
        description="飞书集成配置，用于在飞书聊天中接入 macchiatoBot。",
    )
