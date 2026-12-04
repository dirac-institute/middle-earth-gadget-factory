"""Build an agent's prompt: prompts/common.md, then prompts/<agent>.md.

Placeholders are @NAME@ (not {name}, which is common in the code and config
examples prompts contain). Every prompt gets @AGENT_NAME@ and @AUTONOMY@
(the policy text from config/autonomy.toml); callers supply the rest. A
placeholder left unfilled is an error, so a typo can't reach an agent.
"""
from __future__ import annotations

import re

from . import autonomy
from .config import FACTORY_ROOT, Config

PROMPTS = FACTORY_ROOT / "prompts"
PLACEHOLDER = re.compile(r"@[A-Z][A-Z_]*@")


def render(cfg: Config, agent: str, **values: str) -> str:
    text = (PROMPTS / "common.md").read_text() + "\n" + (PROMPTS / f"{agent}.md").read_text()
    values = {"AGENT_NAME": agent, "AUTONOMY": autonomy.prompt_text(cfg.autonomy), **values}
    return _fill(text, values, f"prompt {agent}")


def fragment(path: str, **values: str) -> str:
    """A piece of a prompt (prompts/<path>.md), filled in, to pass to render()
    as a value: e.g. the coder's workspace section."""
    return _fill((PROMPTS / f"{path}.md").read_text(), values, f"prompt part {path}")


def _fill(text: str, values: dict, what: str) -> str:
    missing = set()

    # One pass over the template, so text inside a value (an issue title,
    # say) is never itself treated as a placeholder.
    def fill(m: re.Match) -> str:
        key = m.group(0).strip("@")
        if key not in values:
            missing.add(key)
            return m.group(0)
        return str(values[key])

    text = PLACEHOLDER.sub(fill, text)
    if missing:
        raise ValueError(f"{what}: no value for placeholders {sorted(missing)}")
    return text
