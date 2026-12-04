"""Claude Code as the agent runtime.

Login: a long-lived token made with `claude setup-token` on any machine
logged in to the Claude account, stored in the secrets directory as
claude-oauth-token, and given to Claude Code as CLAUDE_CODE_OAUTH_TOKEN.
Unlike the login in ~/.claude/.credentials.json it is not refreshed (and so
not rotated) as it's used, so any number of copies keep working until it
expires, about a year after it was made. An Anthropic API key
(anthropic-api-key) works instead, billed per token.

Sessions run headless: `claude -p` with the prompt on stdin, writing
stream-json events (one JSON object per line) to stdout, which the controller
saves as the transcript. The last event, type "result", has the final
message.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..secrets import Secrets
from .base import Provider, SessionResult

# Warn this many days before a setup-token token (valid ~365 days) runs out.
TOKEN_LIFETIME_DAYS = 365
TOKEN_WARN_DAYS = 30

AUTH_ERROR = re.compile(
    r"invalid api key|please run /login|oauth token has expired|authentication_error"
    r"|401 unauthorized|not logged in|token.*(revoked|expired)",
    re.IGNORECASE,
)


class ClaudeCode(Provider):
    name = "claude-code"

    def __init__(self, version: str):
        self.version = version

    def credential_secrets(self, secrets: Secrets) -> dict[str, str]:
        if secrets.has("claude-oauth-token"):
            return {"CLAUDE_CODE_OAUTH_TOKEN": "claude-oauth-token"}
        return {"ANTHROPIC_API_KEY": "anthropic-api-key"}

    def credential_problems(self, secrets: Secrets) -> list[str]:
        if secrets.has("claude-oauth-token"):
            left = TOKEN_LIFETIME_DAYS - secrets.age_days("claude-oauth-token")
            if left < TOKEN_WARN_DAYS:
                return [f"the Claude token is {TOKEN_LIFETIME_DAYS - left:.0f} days old "
                        f"and expires in about {max(left, 0):.0f} days"]
        return []

    def refresh_instructions(self) -> str:
        return ("on a machine logged in to the Claude account, run `claude setup-token` and "
                "write the token it prints to `claude-oauth-token` in the secrets directory "
                "(see SECRETS.md). The next run picks it up; nothing needs restarting.")

    def _settings(self, deny_rules: list[str], guarded: bool) -> dict:
        settings = {
            "permissions": {"deny": deny_rules},
            # Agent commits and PRs say where they came from in their own words.
            "includeCoAuthoredBy": False,
        }
        if guarded:
            # A PreToolUse hook: Claude Code runs this before every Bash
            # command and refuses the command if it exits with status 2.
            settings["hooks"] = {"PreToolUse": [{
                "matcher": "Bash",
                "hooks": [{"type": "command",
                           "command": "python3 /run/factory/agent-entry.py guard"}],
            }]}
        return settings

    def _base(self, deny_rules: list[str], guard_rules: list[dict]) -> dict:
        return {
            "env": {
                # Claude Code won't skip permission prompts as root without it.
                # Every place an agent runs is a sandbox (a container or VM).
                "IS_SANDBOX": "1",
                # The version is pinned in config/factory.toml; don't drift.
                "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
            "home_files": {
                ".claude/settings.json": self._settings(deny_rules, bool(guard_rules)),
                # Skip the first-run screens a headless session can't answer.
                ".claude.json": {"hasCompletedOnboarding": True,
                                 "bypassPermissionsModeAccepted": True},
            },
            "guard": guard_rules,
        }

    def launch_spec(self, *, model, max_turns, deny_rules, guard_rules, workdir, prompt_file) -> dict:
        spec = self._base(deny_rules, guard_rules)
        argv = ["claude", "-p", "--permission-mode", "bypassPermissions",
                "--output-format", "stream-json", "--verbose",
                "--max-turns", str(max_turns)]
        if model:
            argv += ["--model", model]
        spec.update(argv=argv, workdir=workdir, stdin_file=prompt_file)
        return spec

    def health_check_spec(self, prompt_file) -> dict:
        spec = self._base([], [])
        spec.update(argv=["claude", "-p", "--model", "haiku", "--max-turns", "1",
                          "--output-format", "stream-json", "--verbose"],
                    workdir="/tmp", stdin_file=prompt_file)
        return spec

    def install_script_env(self) -> dict[str, str]:
        return {"CLAUDE_CODE_VERSION": self.version}

    def read_result(self, transcript: Path) -> SessionResult:
        result = None
        tail = []
        try:
            for line in transcript.read_text(errors="replace").splitlines():
                tail = (tail + [line])[-20:]
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "result":
                    result = event
        except OSError as e:
            return SessionResult(False, "", False, f"no transcript: {e}")

        raw_tail = "\n".join(tail)
        if result is None:
            return SessionResult(False, "", bool(AUTH_ERROR.search(raw_tail)),
                                 "no result event; last output:\n" + raw_tail)
        text = str(result.get("result") or "")
        failed = bool(result.get("is_error")) or result.get("subtype") != "success"
        return SessionResult(
            ok=not failed,
            text=text,
            auth_failed=failed and bool(AUTH_ERROR.search(text + raw_tail)),
            detail=f"subtype={result.get('subtype')} turns={result.get('num_turns')} "
                   f"cost_usd={result.get('total_cost_usd')}",
        )
