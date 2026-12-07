"""严格配置基类：禁止静默忽略未知或废弃字段。"""

from pydantic import BaseModel, ConfigDict


class StrictConfigModel(BaseModel):
    """所有配置模型的公共基类（``extra="forbid"``）。"""

    model_config = ConfigDict(extra="forbid")
