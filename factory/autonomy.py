"""Turn config/autonomy.toml into prompt text, deny rules and guard rules.

config/autonomy.toml is the one place the merge/deploy policy is written;
everything that needs it comes through here.
"""
from __future__ import annotations


def prompt_text(autonomy: dict) -> str:
    parts = []
    for name, section in autonomy.items():
        key = "allowed_text" if section.get("allowed") else "denied_text"
        parts.append(section[key].strip())
    return "\n\n".join(parts)


def deny_rules(autonomy: dict) -> list[str]:
    rules: list[str] = []
    for section in autonomy.values():
        if not section.get("allowed"):
            rules.extend(section.get("deny_rules", []))
    return rules


def guard_rules(autonomy: dict) -> list[dict]:
    """[{"pattern": regex, "message": text}] for the pre-command guard."""
    rules = []
    for section in autonomy.values():
        if not section.get("allowed"):
            message = section.get("block_message", "Blocked by factory policy.").strip()
            rules.extend({"pattern": p, "message": message}
                         for p in section.get("block_patterns", []))
    return rules
