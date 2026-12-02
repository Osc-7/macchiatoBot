"""Pluggable execution backends for Thread-native subagents."""

from .a2a_runner import A2ARunner
from .acp_runner import ACPRunner
from .base import RunnerContext, SubagentRunner
from .native_runner import NativeRunner

__all__ = ["A2ARunner", "ACPRunner", "NativeRunner", "RunnerContext", "SubagentRunner"]
