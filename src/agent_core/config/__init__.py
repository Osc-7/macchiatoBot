"""配置管理包：按领域拆分的严格 Pydantic 模型（``extra="forbid"``）与加载器。"""

from .automation import (
    AutomationConfig,
    AutomationJobConfig,
    PlanningConfig,
    PlanningWeightsConfig,
    PlanningWorkingHoursConfig,
    TimeConfig,
)
from .base import StrictConfigModel
from .channels import (
    FeishuConfig,
    ShuiyuanConfig,
    ShuiyuanMemoryConfig,
    ShuiyuanRateLimitConfig,
)
from .integrations import (
    CanvasIntegrationConfig,
    MCPConfig,
    MCPServerConfig,
    SjtuJwConfig,
)
from .llm import (
    CapabilitiesModel,
    LLMConfig,
    ModelPricingConfig,
    PricingTierConfig,
    ProviderEntry,
)
from .loader import (
    RUNTIME_PROVIDERS_FILENAME,
    expand_env_vars_in_providers,
    find_config_file,
    get_config,
    load_config,
    load_llm_catalog_snapshot,
    persist_runtime_provider,
    reset_config,
    resolve_llm_providers_dir,
    resolve_runtime_providers_path,
    user_config_dir,
)
from .memory import MemoryConfig
from .runtime import (
    A2AAgentConfig,
    ACPAgentConfig,
    AgentConfig,
    Config,
    ErrorReportingConfig,
    LoggingConfig,
    MultiAgentConfig,
    PermissionsConfig,
)
from .tools import (
    CommandToolsConfig,
    FileToolsConfig,
    SkillsConfig,
    ToolsConfig,
    ToolTemplateConfig,
)

__all__ = [
    "StrictConfigModel",
    "CapabilitiesModel",
    "PricingTierConfig",
    "ModelPricingConfig",
    "ProviderEntry",
    "LLMConfig",
    "CanvasIntegrationConfig",
    "SjtuJwConfig",
    "MCPServerConfig",
    "MCPConfig",
    "ShuiyuanMemoryConfig",
    "ShuiyuanRateLimitConfig",
    "ShuiyuanConfig",
    "FeishuConfig",
    "MemoryConfig",
    "FileToolsConfig",
    "CommandToolsConfig",
    "SkillsConfig",
    "ToolTemplateConfig",
    "ToolsConfig",
    "TimeConfig",
    "PlanningWorkingHoursConfig",
    "PlanningWeightsConfig",
    "PlanningConfig",
    "AutomationJobConfig",
    "AutomationConfig",
    "AgentConfig",
    "LoggingConfig",
    "ErrorReportingConfig",
    "PermissionsConfig",
    "ACPAgentConfig",
    "A2AAgentConfig",
    "MultiAgentConfig",
    "Config",
    "RUNTIME_PROVIDERS_FILENAME",
    "expand_env_vars_in_providers",
    "resolve_llm_providers_dir",
    "find_config_file",
    "load_config",
    "get_config",
    "reset_config",
    "resolve_runtime_providers_path",
    "persist_runtime_provider",
    "load_llm_catalog_snapshot",
    "user_config_dir",
]
