"""Load config/factory.toml and config/autonomy.toml into plain dataclasses."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# The repo checkout this code runs from (/opt/factory in the controller image).
FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("FACTORY_CONFIG_DIR", FACTORY_ROOT / "config"))


# Where coding agents work on a repo (`workspace` in [[repos]]).
WORKSPACES = {
    "vm": "a sandbox VM standing in for the repo's production host",
    "generic": "a generic sandbox VM with a stand-in identity, not faithful to production "
               "in the ways listed",
    "container": "the agent container: code and tests only, no host to deploy to",
    "none": "nowhere: prioritized and costed, never worked on",
}

# The stand-in service account's ids in generic sandboxes. Made up: shaped
# like IT's ids, but not those of any repo in config/factory.toml.
GENERIC_UID = 1999999
GENERIC_GID = 2199999


@dataclass
class Repo:
    name: str
    github: str
    workspace: str
    vm_name: str = ""
    fqdn: str = ""
    svc_user: str = ""
    svc_uid: int = 0
    svc_gid: int = 0
    # What a generic sandbox doesn't reproduce for this repo, one line each.
    not_faithful: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.workspace not in WORKSPACES:
            raise ValueError(f"repo {self.name}: workspace must be one of {sorted(WORKSPACES)}, "
                             f"not {self.workspace!r}")
        if self.workspace == "vm" and not (self.vm_name and self.fqdn and self.svc_user):
            raise ValueError(f"repo {self.name}: a vm workspace needs vm_name, fqdn and svc_user")
        if self.workspace == "generic":
            if not self.not_faithful:
                raise ValueError(f"repo {self.name}: a generic workspace needs a not_faithful list")
            # A made-up identity, unless the config gives one. The .test
            # domain is reserved (RFC 2606), so the name can't be a real host.
            self.vm_name = self.vm_name or self.name.removeprefix("middle-earth-")
            self.fqdn = self.fqdn or f"{self.vm_name}.sandbox.test"
            self.svc_user = self.svc_user or f"astro-{self.vm_name}"
            self.svc_uid = self.svc_uid or GENERIC_UID
            self.svc_gid = self.svc_gid or GENERIC_GID
        elif self.not_faithful:
            raise ValueError(f"repo {self.name}: not_faithful is only for generic workspaces")

    @property
    def workable(self) -> bool:
        return self.workspace != "none"

    @property
    def in_vm(self) -> bool:
        """Coding agents work on it in a sandbox VM (faithful or generic)."""
        return self.workspace in ("vm", "generic")


@dataclass
class AgentSettings:
    model: str = ""
    max_turns: int = 200
    time_limit_minutes: int = 60
    # Stop a session whose transcript hasn't grown for this long; 0: never.
    idle_minutes: int = 30


@dataclass
class Config:
    secrets_dir: Path
    state_dir: Path
    schedule_times: dict[str, list[str]]   # run kind -> times of day
    start_window_minutes: int
    run_limit_minutes: int
    min_minutes_for_session: int
    max_coding_sessions: int
    factory_repo: str
    project: int                           # the kanban board: org project number, 0 = none
    board_sync_minutes: int                # how often to add new items to the board, 0 = never
    git_name: str
    git_email: str
    post_run_summary: bool
    provider: str
    claude_code_version: str
    agents: dict[str, AgentSettings]
    sandbox: dict
    repos: list[Repo]
    autonomy: dict = field(default_factory=dict)
    # [slack]: the channel the bot posts to ("" = the webhook only), and the
    # Slack member IDs whose commands it takes (empty = nobody's).
    slack_channel: str = ""
    slack_allowed_users: list[str] = field(default_factory=list)
    # [usage]: the plan-usage gate (factory/usage.py).
    usage_gate: bool = True
    usage_five_hour_buffer: float = 15.0
    usage_week_buffer: float = 30.0

    def repo(self, github: str) -> Repo | None:
        for r in self.repos:
            if r.github.lower() == github.lower():
                return r
        return None

    @property
    def project_owner(self) -> str:
        """The org that owns the board: the factory repo's."""
        return self.factory_repo.partition("/")[0]

    # Directories under state_dir, made on first use.
    def state(self, *parts: str) -> Path:
        p = self.state_dir.joinpath(*parts)
        p.mkdir(parents=True, exist_ok=True)
        return p


def load(config_dir: Path = CONFIG_DIR) -> Config:
    with open(config_dir / "factory.toml", "rb") as f:
        raw = tomllib.load(f)
    with open(config_dir / "autonomy.toml", "rb") as f:
        autonomy = tomllib.load(f)

    # Environment overrides, mainly for running outside the container.
    secrets_dir = os.environ.get("FACTORY_SECRETS_DIR", raw["paths"]["secrets_dir"])
    state_dir = os.environ.get("FACTORY_STATE_DIR", raw["paths"]["state_dir"])

    sched, gh, rt = raw["schedule"], raw["github"], raw["agent_runtime"]
    slack = raw.get("slack", {})
    usage = raw.get("usage", {})
    return Config(
        secrets_dir=Path(secrets_dir),
        state_dir=Path(state_dir),
        schedule_times={"session": list(sched.get("session_times", [])),
                        "prioritize": list(sched.get("prioritize_times", [])),
                        "login-check": list(sched.get("login_check_times", []))},
        start_window_minutes=sched["start_window_minutes"],
        run_limit_minutes=sched["run_limit_minutes"],
        min_minutes_for_session=sched["min_minutes_for_session"],
        max_coding_sessions=sched["max_coding_sessions"],
        factory_repo=gh.get("factory_repo", ""),
        project=int(gh.get("project", 0)),
        board_sync_minutes=int(sched.get("board_sync_minutes", 0)),
        git_name=gh["git_name"],
        git_email=gh["git_email"],
        post_run_summary=slack.get("post_run_summary", True),
        provider=rt["provider"],
        claude_code_version=rt["claude_code_version"],
        agents={k: AgentSettings(**v) for k, v in raw.get("agents", {}).items()},
        sandbox=raw["sandbox"],
        repos=[Repo(**r) for r in raw.get("repos", [])],
        autonomy=autonomy,
        slack_channel=slack.get("channel", ""),
        slack_allowed_users=[str(u) for u in slack.get("allowed_users", [])],
        usage_gate=bool(usage.get("gate", True)),
        usage_five_hour_buffer=float(usage.get("five_hour_buffer", 15)),
        usage_week_buffer=float(usage.get("week_buffer", 30)),
    )
