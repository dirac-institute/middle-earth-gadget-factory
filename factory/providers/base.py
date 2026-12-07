"""What the factory needs from an AI agent runtime.

Everything specific to one runtime (Claude Code today; perhaps a local model
later) lives in a Provider subclass: which secrets hold its login and where
they go, how its home directory is set up, the command line that runs one
agent session, how to read the session's result, and how a person logs it
in again. The rest of the factory only talks to this interface.

A provider doesn't run anything itself. It produces a "launch spec": a plain
dict, saved as launch.json, that images/agent/agent-entry.py follows inside
the agent's container or sandbox VM. See that file for the fields.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from ..secrets import Secrets


@dataclass
class SessionResult:
    ok: bool              # the session ran to its end without a runtime error
    text: str             # the agent's final message
    auth_failed: bool     # the runtime said its login was rejected
    detail: str = ""      # error detail for the log
    # What the session took, for the run's accounting (None if not reported).
    turns: int | None = None
    cost_usd: float | None = None   # list-price equivalent, whatever the plan
    api_minutes: float | None = None  # time spent waiting on the model
    # Tokens, summed over the session: {"input", "output", "cache_read",
    # "cache_write"}; and the same per model, with "cost_usd", in "models".
    tokens: dict | None = None
    models: dict | None = None
    # The main conversation's context, in tokens: "first" (the prompt and
    # system prompt, at the first model call), "peak", "window" (the model's
    # limit), "compactions" (times it was summarized to fit).
    context: dict | None = None


class Provider(ABC):
    name = ""
    # The directory under $HOME holding the runtime's state, including the
    # login files. The controller keeps it after a container session so it
    # can collect a refreshed login.
    state_dir = ""

    @abstractmethod
    def credential_files(self) -> dict[str, str]:
        """{path under $HOME: secret name}: login files copied in for each session.

        The runtime may update them during the session (a refreshed login);
        the controller copies them back to the secrets directory afterwards.
        """

    @abstractmethod
    def valid_credentials(self, name: str, text: str) -> bool:
        """Is this (copied back) login file complete and usable?"""

    @abstractmethod
    def credential_problems(self, secrets: Secrets) -> list[str]:
        """Warnings about the stored login a person should act on (empty if fine)."""

    @abstractmethod
    def refresh_instructions(self) -> str:
        """How a person logs the factory in again, for Slack messages."""

    @abstractmethod
    def login_argv(self, sso: bool) -> list[str]:
        """The interactive command that logs in, run by `factoryctl login`."""

    @abstractmethod
    def launch_spec(self, *, model: str, max_turns: int, deny_rules: list[str],
                    guard_rules: list[dict], workdir: str, prompt_file: str) -> dict:
        """The runtime part of a launch spec (argv, env, home_files, guard).

        deny_rules: the runtime's own permission rules (Claude Code syntax).
        guard_rules: regexes for agent-entry.py's guard, which the runtime
        must call before every shell command if it can.
        """

    @abstractmethod
    def health_check_spec(self, prompt_file: str) -> dict:
        """A launch spec for a tiny session that only proves the login works."""

    @abstractmethod
    def read_result(self, transcript: Path) -> SessionResult:
        """Read a finished session's output (as saved by the controller)."""

    def plan_usage(self, secrets: Secrets) -> dict | None:
        """How much of the plan's usage limits the account has used, now.

        A dict with "five_hour" and "seven_day" (percent used of the rolling
        5-hour window and of the week) and "five_hour_resets_at",
        "seven_day_resets_at" (ISO times, None while a window isn't open).
        None if this runtime can't tell (then usage isn't metered or gated).
        Raises any exception if it should be able to tell but can't.
        """
        return None
