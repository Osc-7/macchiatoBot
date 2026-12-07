"""时间、任务规划与自动化定时任务配置模型。"""

from typing import List, Literal, Optional

from pydantic import Field, model_validator

from .base import StrictConfigModel


class TimeConfig(StrictConfigModel):
    """时间配置"""

    timezone: str = Field(default="Asia/Shanghai", description="时区")


class PlanningWorkingHoursConfig(StrictConfigModel):
    """单条工作时段配置。"""

    weekday: int = Field(
        ...,
        ge=1,
        le=7,
        description="星期几（1=周一，7=周日）",
    )
    start: str = Field(..., description="开始时间（HH:MM）")
    end: str = Field(..., description="结束时间（HH:MM）")


class PlanningWeightsConfig(StrictConfigModel):
    """规划评分权重配置。"""

    urgency: float = Field(default=0.4, ge=0.0, description="DDL 紧迫度权重")
    difficulty: float = Field(default=0.3, ge=0.0, description="任务难度权重")
    importance: float = Field(default=0.3, ge=0.0, description="用户重视度权重")
    overdue_bonus: float = Field(default=0.2, ge=0.0, description="逾期加权项")


class PlanningConfig(StrictConfigModel):
    """任务规划配置。"""

    timezone: str = Field(default="Asia/Shanghai", description="规划时区")
    lookahead_days: int = Field(
        default=7,
        ge=1,
        description="默认规划窗口天数",
    )
    min_block_minutes: int = Field(
        default=30,
        ge=1,
        description="最小时间块（分钟）",
    )
    break_minutes_after_task: int = Field(
        default=15,
        ge=0,
        description="每个任务后的休息时间（分钟），0 表示不插入休息",
    )
    prefer_weekday_slots: bool = Field(
        default=True,
        description="是否优先使用工作日时段（周一到周五），周末仅作补充",
    )
    working_hours: List[PlanningWorkingHoursConfig] = Field(
        default_factory=list,
        description="每周工作时段配置",
    )
    weights: PlanningWeightsConfig = Field(
        default_factory=PlanningWeightsConfig,
        description="规划评分权重",
    )


class AutomationJobConfig(StrictConfigModel):
    """单个自动化定时任务配置。

    这是一个高层配置入口，供用户在 config.yaml 中用以下几种方式声明后台定时任务：
    1. “任务描述 + 间隔时间”（interval）
    2. “任务描述 + 每天单个时刻”（daily_time）
    3. “任务描述 + 每天多个时刻”（times）
    4. “任务描述 + 起始时刻 + 间隔时间”（start_time + interval）
    5. “任务描述 + 一次性触发时间”（run_at / once_at，触发一次后自动停用）
    加载时会被转换为 automation 子系统中的 JobDefinition。
    """

    name: str = Field(
        ...,
        description="任务的稳定标识名，与 memory_owner 一起用于 config 同步时的匹配键；对应落盘后的 payload_template.name。",
    )
    description: str = Field(
        ...,
        description="任务触发时给 Agent 的自然语言指令，例如“请调用 sync_sources(source='email') 并输出操作+结果”。",
    )
    interval_minutes: Optional[int] = Field(
        default=None,
        ge=1,
        description="任务执行间隔（分钟）。仅在 interval 模式或与 start_time 搭配时必填；若已配置 daily_time/times，则可以省略。",
    )
    daily_time: Optional[str] = Field(
        default=None,
        description="可选：每天触发的本地时间（HH:MM，采用 time.timezone 时区）。设置后语义为“每天这个时间点执行一次”。",
    )
    times: Optional[List[str]] = Field(
        default=None,
        description='可选：每天多个固定触发时间（HH:MM）列表，例如 ["08:00", "14:00", "20:00"]。若设置则优先于 daily_time。',
    )
    start_time: Optional[str] = Field(
        default=None,
        description="可选：起始时间（HH:MM），与 interval_minutes 搭配，表示“从 start_time 开始，每隔 interval_minutes 分钟触发一次”。",
    )
    weekdays: Optional[List[int]] = Field(
        default=None,
        description=(
            "可选：限定星期，ISO 编号（1=周一 … 7=周日）。需要配合 daily_time/times 使用。"
            "例如 [1] 表示只在周一触发，避免每天唤醒后靠指令自检空跑。"
        ),
    )
    month_days: Optional[List[int]] = Field(
        default=None,
        description="可选：限定每月哪几天（1-31）。需要配合 daily_time/times 使用。",
    )
    months: Optional[List[int]] = Field(
        default=None,
        description="可选：限定哪几个月（1-12）。需要配合 daily_time/times 使用。",
    )
    catch_up: bool = Field(
        default=False,
        description="错过的计划时刻是否补跑最近一格（不回放整个空档）。默认否，错过就等下一次。",
    )
    until: Optional[str] = Field(
        default=None,
        description=(
            "可选：到期时间（ISO-8601 或 YYYY-MM-DD）。超过它不再触发，并自动停用任务。"
            "例如学期结束后课表同步自动收尾，不需要手动禁用。"
        ),
    )
    count: Optional[int] = Field(
        default=None,
        ge=1,
        description="可选：总共最多触发多少次（配额用尽后自动停用）。手动触发不消耗配额。",
    )
    skip_dates: Optional[List[str]] = Field(
        default=None,
        description='可选：跳过某些日期（YYYY-MM-DD），等价日历里的 EXDATE，例如 ["2026-10-21", "2026-11-04"]。',
    )
    run_at: Optional[str] = Field(
        default=None,
        description="可选：一次性触发时间（ISO-8601），例如 2026-03-09T21:30:00+08:00。触发一次后自动停用。",
    )
    one_shot: bool = Field(
        default=False,
        description="是否按一次性任务执行。若提供 run_at 则会自动视为 true。",
    )
    user_id: str = Field(
        default="default",
        description="逻辑用户 ID，用于区分不同用户的后台任务（通常与记忆库 owner 的 user 段一致，如 cli:root 中的 root）。",
    )
    memory_owner: Optional[str] = Field(
        default=None,
        description=(
            '可选：记忆库 owner 标识，例如 "cli:root"、"feishu:some_user"。'
            "配置后，自动化任务将在该 owner 的上下文和记忆下运行；未配置时，不加载任何长期/内容/对话历史记忆。"
        ),
    )
    core_mode: Optional[Literal["full", "sub", "background"]] = (
        Field(
            default=None,
            description=(
                "可选：CoreProfile.mode 权限模式。"
                "可选 full / sub / background。未配置时，自动化队列默认使用 background。"
            ),
        )
    )
    tool_template: Optional[str] = Field(
        default=None,
        description="可选：工具模板名，例如 default / shuiyuan / cron；未配置时按 Core 创建入口自动推导。",
    )
    remote_login: Optional[str] = Field(
        default=None,
        description="可选：远程工作区登录别名（等同 /remote-use 的 login）。配置后任务执行前会尝试绑定远程 worker。",
    )
    remote_path: Optional[str] = Field(
        default="~",
        description="可选：远程工作区路径（等同 /remote-use 的 path），默认 ~。",
    )
    remote_profile: Optional[Literal["strict", "dev", "host-user", "host-admin"]] = (
        Field(
            default="dev",
            description="可选：远程权限档位，默认 dev。",
        )
    )
    remote_ttl_seconds: Optional[int] = Field(
        default=None,
        ge=1,
        description="可选：远程工作区租约 TTL（秒），为空表示使用远程状态默认 TTL。",
    )
    remote_required: bool = Field(
        default=True,
        description=(
            "远程绑定失败时是否直接让任务失败。默认 true（避免悄悄回落到本机执行）；"
            "设为 false 时会记录告警并回落本地执行。"
        ),
    )
    write_recent_topic: bool = Field(
        default=False,
        description=(
            "可选：任务 evict 时是否把会话摘要写入 recent_topic。"
            "默认 false（定时任务的产出是推送给用户的消息，写入会刷屏最近话题窗口）；"
            "moltbook 类需要留存执行记录的 full 任务可显式开启。"
        ),
    )
    notify_wake: bool = Field(
        default=False,
        description=(
            "可选：定时任务结果写入主 Thread inbox 后是否立即唤醒主会话 Agent 跑一轮汇报。"
            "默认 false（静默入 inbox 供下次用户消息自然消费，避免与飞书活动通知卡片重复）。"
        ),
    )
    enabled: bool = Field(
        default=True,
        description="是否启用该任务。",
    )

    @model_validator(mode="after")
    def _mark_run_at_one_shot(self) -> "AutomationJobConfig":
        if self.run_at:
            object.__setattr__(self, "one_shot", True)
        return self


class AutomationConfig(StrictConfigModel):
    """自动化定时任务整体配置。"""

    jobs: List[AutomationJobConfig] = Field(
        default_factory=list,
        description="通过配置声明的自动化定时任务列表。",
    )
