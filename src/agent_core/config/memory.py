"""记忆与上下文压缩配置模型。"""

from typing import List, Optional

from pydantic import Field

from .base import StrictConfigModel


class MemoryConfig(StrictConfigModel):
    """记忆系统配置"""

    enabled: bool = Field(default=True, description="是否启用记忆系统")

    memory_base_dir: str = Field(
        default="./data/memory",
        description="记忆库根目录；各 owner 路径为 {base}/{frontend}/{user}/ 下含 content/、long_term/、chat_history.db",
    )

    # 工作记忆
    max_working_tokens: int = Field(
        default=80000,
        ge=1000,
        description="工作记忆最大 token 数，超过阈值触发窗口总结",
    )
    context_window_ratio: Optional[float] = Field(
        default=0.75,
        gt=0.0,
        le=1.0,
        description=(
            "按当前活跃模型 context_window 的比例计算压缩阈值，与 max_working_tokens / "
            "profile.max_context_tokens 取较小值；切换模型时自动适配（如从 1M 模型切到 200k "
            "模型时，阈值会随之收紧）。设为 None 关闭按比例计算。"
        ),
    )
    max_tool_result_tokens: Optional[int] = Field(
        default=30000,
        ge=0,
        description=(
            "单个 tool result 的 token 上限。超出时 messages 内只保留 head+tail preview "
            "与显式截断标记，完整内容会落盘到工作区 .tool_results/ 目录，AI 可用 "
            "read_file/cat/grep 检索。防止单条工具结果（如 MCP stdout、web_search）"
            "一次撑爆模型上下文窗口。设为 None 或 0 关闭此机制。"
        ),
    )
    tool_result_overflow_dir: str = Field(
        default=".tool_results",
        description=(
            "tool result 转储文件存放的子目录（相对工作区根）。"
            "对 bash_workspace_admin 的 Core，转储目录会改放到对应的 /tmp/macchiato/{frontend}/{user}/，"
            "避免污染项目根。"
        ),
    )
    clear_stale_tool_results: bool = Field(
        default=True,
        description=(
            "发 LLM 前 / 压缩后清扫历史超大 tool_result：保留最近 N 条完整内容，"
            "更早的大结果替换为短占位（不破坏 tool_call 配对）。"
        ),
    )
    keep_recent_tool_results: int = Field(
        default=6,
        ge=0,
        description="L2 清扫时保留的最近 tool_result 条数（完整内容）。",
    )
    clear_tool_result_min_tokens: int = Field(
        default=2000,
        ge=0,
        description="L2 清扫阈值：仅替换估算 tokens 大于此值的历史 tool_result。",
    )

    # 短期记忆
    memory_md_inject_chars: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "MEMORY.md 注入 system prompt 的字符上限；None 或 0 表示全量注入（不截断）。"
            "超限时只注入前 N 字符并附提示，其余内容需 read_file 查看。"
        ),
    )

    # Session 切分
    idle_timeout_minutes: int = Field(
        default=30,
        ge=1,
        description="用户无操作超过此分钟数后，下次输入前自动切分 session",
    )

    # 检索策略
    recall_top_n: int = Field(
        default=5,
        ge=1,
        description="记忆检索返回的最大条目数",
    )
    recall_score_threshold: float = Field(
        default=0.3,
        ge=0.0,
        le=1.0,
        description="记忆检索的最低得分阈值",
    )
    force_recall: bool = Field(
        default=False,
        description="是否强制在每轮对话前执行记忆检索；默认关闭，由 runtime_memory 决策框架引导按需检索",
    )

    # Recent topic 章节化写入
    recent_topic_max_chapters_per_base: int = Field(
        default=8,
        ge=1,
        description="同一 base session（如 feishu:user:{uid}）在 recent_topic 中最多保留的章节条目数，超出触发合并",
    )
    recent_topic_merge_batch: int = Field(
        default=4,
        ge=1,
        description="recent_topic 单 base session 章节超限时，每次合并的最老条目数",
    )
    recent_topic_write_on_compress: bool = Field(
        default=True,
        description="是否在上下文压缩时向 recent_topic 写入章节条目；可关闭以回滚到老模式",
    )

    # QMD 集成
    qmd_enabled: bool = Field(
        default=False,
        description="是否启用 QMD 作为长期/内容记忆的语义检索后端",
    )
    qmd_command: str = Field(
        default="qmd",
        description="QMD CLI 命令路径",
    )

    # Principal 级跨 Thread 共享实时状态 (LIVE_STATE)
    live_state_enabled: bool = Field(
        default=True,
        description="是否启用同 Principal/Space 跨 Thread 共享实时状态板 (LIVE_STATE)",
    )
    live_state_provider: str = Field(
        default="",
        description="后台整理 LIVE_STATE 使用的 LLM provider 名称；留空则复用 llm.active",
    )
    live_state_debounce_seconds: float = Field(
        default=900.0,
        ge=5.0,
        description="活跃 Thread 对话停顿多少秒后触发后台 LIVE_STATE 增量整理（默认 900s = 15 分钟）",
    )
    live_state_turn_threshold: int = Field(
        default=12,
        ge=0,
        description="单 Thread 连续累计多少轮未同步新对话时立即后台触发一次整理（0 表示仅靠防抖与跨 Thread flush）",
    )
    live_state_chat_flush_timeout_seconds: float = Field(
        default=6.0,
        ge=0.0,
        description="切换到同 Principal 另一条 chat Thread 且存在未同步新对话时，同步等待 flush 的最大秒数（0 表示不等待）",
    )
    live_state_cron_flush_timeout_seconds: float = Field(
        default=15.0,
        ge=0.0,
        description="cron 任务启动前同步等待同 Principal 未同步对话 flush 到 LIVE_STATE 的最大秒数",
    )
    live_state_max_items: int = Field(
        default=25,
        ge=1,
        le=100,
        description="每个 Principal/Space 最多保留的 LIVE_STATE 条目数",
    )
    # 话题 Thread ↔ 主对话自动双端同步（开窗主线摘要 + 空闲/归档静默回写结论卡）
    topic_digest_enabled: bool = Field(
        default=True,
        description="是否启用非主线话题 Thread 空闲/归档后静默回写折叠结论卡到主对话",
    )
    topic_digest_idle_seconds: float = Field(
        default=7200.0,
        ge=60.0,
        description="话题 Thread 静置多少秒后自动生成折叠结论卡回写主对话（默认 7200s = 2 小时）",
    )
    topic_digest_scan_interval_seconds: float = Field(
        default=300.0,
        ge=15.0,
        description="后台扫描重启前遗留未回写空闲话题的周期秒数（默认 300s = 5 分钟）",
    )
    topic_main_seed_max_chars: int = Field(
        default=1200,
        ge=0,
        le=4000,
        description="新开话题 Thread 首轮自动注入主对话近期摘要的最大字符数（0 表示关闭）",
    )
    live_state_max_chars: int = Field(
        default=1800,
        ge=200,
        description="注入上下文时的 LIVE_STATE 快照最大字符数",
    )
    live_state_export_md: bool = Field(
        default=True,
        description="每次 LIVE_STATE 更新时是否同步导出只读镜像 {memory_dir}/LIVE_STATE.md",
    )
    live_state_skip_channels: List[str] = Field(
        default_factory=lambda: ["shuiyuan"],
        description="跳过后台 LIVE_STATE 整理的渠道列表（节省公开社区渠道的小模型开销）",
    )

    # Recall 检索增强（移出 system_prompt、去重、跨 Thread 与工作区 journal 检索）
    recall_cross_thread_enabled: bool = Field(
        default=True,
        description="触发 recall 时是否同时检索同 Principal 其他 Thread 的历史对话 (threads.db events_fts)",
    )
    recall_journal_enabled: bool = Field(
        default=True,
        description="触发 recall 时是否同时检索当前活跃工作区（本机或远程 worker）下的 .macchiato/journal/*.md",
    )
    recall_max_chars: int = Field(
        default=1000,
        ge=200,
        description="单轮附加在 user 消息前的 <memory-recall> 块最大字符数",
    )
