"""Claude Code as the agent runtime.

Login: the factory has its own Claude login (made with `factoryctl login`,
which runs `claude auth login` in an agent container), stored as the
secrets file claude-credentials.json: a copy of what Claude Code keeps in
~/.claude/.credentials.json. It's copied into each agent's home for its
session.

That login holds a short-lived access token and a refresh token. When the
access token expires, Claude Code uses the refresh token to get a new pair,
and the old refresh token stops working. So after every session the
controller copies the file back to the secrets directory, and the next
session starts from the newest login. This only works because agents run
one at a time. It's also why the factory needs a login of its own: had it
copied the maintainer's, each would keep logging the other out.

Sessions run headless: `claude -p` with the prompt on stdin, writing
stream-json events (one JSON object per line) to stdout, which the controller
saves as the transcript. The last event, type "result", has the final
message.

Plan usage (plan_usage()) comes from the endpoint Claude Code itself calls
for /usage, with the login's access token. It isn't a documented API, so
callers treat any failure as "no reading" (factory/usage.py).
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path

from ..secrets import Secrets
from .base import Provider, SessionResult

CREDENTIALS_SECRET = "claude-credentials.json"
# Warn this many days before the refresh token itself expires (then nothing
# but a new login helps).
REFRESH_WARN_DAYS = 14
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

AUTH_ERROR = re.compile(
    r"invalid api key|please run /login|oauth token has expired|authentication_error"
    r"|401 unauthorized|not logged in|token.*(revoked|expired)|invalid_grant",
    re.IGNORECASE,
)


def _oauth(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    return oauth if isinstance(oauth, dict) else {}


class ClaudeCode(Provider):
    name = "claude-code"
    state_dir = ".claude"

    def __init__(self, version: str):
        self.version = version

    # ── login ────────────────────────────────────────────────────────────────

    def credential_files(self) -> dict[str, str]:
        return {".claude/.credentials.json": CREDENTIALS_SECRET}

    def valid_credentials(self, name: str, text: str) -> bool:
        oauth = _oauth(text)
        return bool(oauth.get("accessToken") and oauth.get("refreshToken"))

    def credential_problems(self, secrets: Secrets) -> list[str]:
        if not secrets.has(CREDENTIALS_SECRET):
            return []   # the presence check reports this
        oauth = _oauth(secrets.get(CREDENTIALS_SECRET))
        if not oauth:
            return [f"{CREDENTIALS_SECRET} isn't a Claude login file"]
        expires_ms = oauth.get("refreshTokenExpiresAt")
        if expires_ms:
            days = (expires_ms / 1000 - time.time()) / 86400
            if days < REFRESH_WARN_DAYS:
                return [f"the factory's Claude login expires in {max(days, 0):.0f} days"]
        return []

    def refresh_instructions(self) -> str:
        return ("on the host, run `deploy/factory.sh ctl login` (add `--sso` for a "
                "single-sign-on login) and finish the login in a browser. It saves the "
                "new login to the secrets directory; nothing needs restarting.")

    def login_argv(self, sso: bool) -> list[str]:
        return ["claude", "auth", "login"] + (["--sso"] if sso else ["--claudeai"])

    # ── sessions ─────────────────────────────────────────────────────────────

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
            "home_secret_files": self.credential_files(),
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
            turns=_number(result.get("num_turns"), int),
            cost_usd=_number(result.get("total_cost_usd"), float),
        )

    # ── plan usage ───────────────────────────────────────────────────────────

    def plan_usage(self, secrets: Secrets) -> dict:
        oauth = _oauth(secrets.get(CREDENTIALS_SECRET))
        if not oauth.get("accessToken"):
            raise RuntimeError(f"{CREDENTIALS_SECRET} has no access token")
        # Only Claude Code refreshes the login (doing it here would race it
        # for the refresh token). Sessions refresh it and the controller saves
        # it after each, so during a run it's fresh; an expired one waits.
        if oauth.get("expiresAt", 0) / 1000 < time.time():
            raise RuntimeError("the access token has expired; Claude Code renews it "
                               "in its next session")
        req = urllib.request.Request(USAGE_URL, headers={
            "Authorization": "Bearer " + oauth["accessToken"],
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "gadget-factory",
        })
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)
        return parse_usage(data)


def _number(value, kind):
    """A number from the result event, or None if it's missing or not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return kind(value)


def parse_usage(data) -> dict:
    """The usage endpoint's answer, as Provider.plan_usage() returns it."""
    if not isinstance(data, dict) or "five_hour" not in data or "seven_day" not in data:
        raise RuntimeError("unexpected answer from the usage endpoint")
    out = {}
    for key in ("five_hour", "seven_day"):
        # A window nobody has used yet (null, or no reset time) is at 0%.
        window = data[key] or {}
        used = window.get("utilization") or 0
        if not isinstance(used, (int, float)):
            raise RuntimeError(f"unexpected {key} utilization from the usage endpoint: {used!r}")
        out[key] = float(used)
        out[key + "_resets_at"] = window.get("resets_at")
    return out
