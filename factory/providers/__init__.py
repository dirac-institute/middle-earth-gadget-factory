"""Agent runtimes. config/factory.toml [agent_runtime] provider picks one."""
from __future__ import annotations

from ..config import Config
from .base import Provider, SessionResult  # noqa: F401 -- re-exported
from .claude_code import ClaudeCode


def get(cfg: Config) -> Provider:
    if cfg.provider == "claude-code":
        return ClaudeCode(cfg.claude_code_version)
    raise ValueError(f"unknown agent_runtime provider: {cfg.provider!r}")
