"""Agent types, and running one agent session in its sandbox.

An agent type is a role: a prompt (prompts/<name>.md), the secrets it is
given, and where it runs:

    "container"  the agent image, with no machine of its own: for agents that
                 only read code and talk to GitHub (and Slack).
    "repo"       wherever the repo it works on says (`workspace` in
                 config/factory.toml): a fresh sandbox VM standing in for a
                 service's production host ("vm"), the same VM with a
                 made-up identity ("generic"), or the agent container for a
                 repo with no host (the factory's own).

To add an agent type, add it to AGENT_TYPES, write its prompt, give it a
[agents.<name>] section in config/factory.toml, and call it from cycle.py.
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import accounting, autonomy, containers, notify, usage
from .config import AgentSettings, Config, Repo
from .providers import Provider, SessionResult
from .sandbox import base_image, seed
from .sandbox.vm import SandboxVM
from .secrets import Secrets

log = logging.getLogger(__name__)

RESULT_LINE = re.compile(r"FACTORY_RESULT:\s*([a-z-]+)")


@dataclass
class AgentType:
    name: str
    runs_in: str                 # "container" or "repo"
    secrets_env: dict[str, str]  # {ENV_VAR: secret name}; the runtime's login comes on top


AGENT_TYPES = {
    "prioritizer": AgentType("prioritizer", "container",
                             {"GH_TOKEN": "github-token",
                              "FACTORY_SLACK_WEBHOOK": "slack-webhook-url"}),
    "coder": AgentType("coder", "repo", {"GH_TOKEN": "github-token"}),
}


@dataclass
class RunContext:
    """What every agent session in one factory run shares."""
    cfg: Config
    secrets: Secrets
    provider: Provider
    run_dir: Path
    deadline: float          # time.monotonic() value the whole run must end by
    # Repos (owner/name, lower case) whose main isn't protected by a ruleset,
    # found by the preflight. Coding agents don't work on them.
    unprotected: set[str] = field(default_factory=set)
    # Plan usage: read around each session, and the gate before it (usage.py).
    meter: "usage.Meter | None" = None
    # What each session took, for usage.jsonl and the summary (accounting.py).
    ledger: "accounting.Ledger | None" = None

    def minutes_left(self) -> float:
        return (self.deadline - time.monotonic()) / 60


@dataclass
class Outcome:
    session: SessionResult
    result: str              # the FACTORY_RESULT value, "" if missing
    transcript: Path
    stopped: str = ""        # watch.TIMEOUT or watch.IDLE if the controller stopped it


def _launch_spec(ctx: RunContext, agent: AgentType, settings: AgentSettings, *,
                 workdir: str, clone: list[dict], extra_env: dict[str, str]) -> tuple[dict, list[str]]:
    """The launch spec for agent-entry.py, and the secret names it needs."""
    spec = ctx.provider.launch_spec(
        model=settings.model, max_turns=settings.max_turns,
        deny_rules=autonomy.deny_rules(ctx.cfg.autonomy),
        guard_rules=autonomy.guard_rules(ctx.cfg.autonomy),
        workdir=workdir, prompt_file="/run/factory/prompt.md")
    # Slack is optional: an agent just doesn't get it if it isn't set up.
    wanted = {var: name for var, name in agent.secrets_env.items()
              if ctx.secrets.has(name) or name != "slack-webhook-url"}
    spec["env"].update({"FACTORY_AGENT_NAME": agent.name, **extra_env})
    spec.update(secrets_dir="/run/factory-secrets", secrets_env=wanted, clone=clone,
                git={"name": ctx.cfg.git_name, "email": ctx.cfg.git_email})
    names = set(wanted.values()) | set(ctx.provider.credential_files().values())
    return spec, sorted(names)


def collect_credentials(ctx: RunContext, read) -> None:
    """After a session: save any login the runtime refreshed.

    read(path under $HOME) returns that file's text from the finished
    session, or None. A refreshed login replaces the old one, which stops
    working, so failing to save it means the next session is logged out:
    that gets reported straight away.
    """
    for rel, name in ctx.provider.credential_files().items():
        text = read(rel)
        if text is None:
            log.warning("couldn't read %s back from the session", rel)
            continue
        text = text.strip()
        if not ctx.provider.valid_credentials(name, text):
            log.warning("%s from the session isn't a usable login; keeping the old one", rel)
            continue
        if ctx.secrets.has(name) and text == ctx.secrets.get(name):
            continue
        try:
            ctx.secrets.write_back(name, text)
            log.info("saved the refreshed login (%s)", name)
        except OSError as e:
            notify.needs_human(ctx.secrets, f"couldn't save the refreshed Claude login ({e}); "
                               "the next run will probably be logged out",
                               ctx.provider.refresh_instructions(), key="login-write-back")


def _outcome(ctx: RunContext, transcript: Path, status: int | str) -> Outcome:
    session = ctx.provider.read_result(transcript)
    found = RESULT_LINE.findall(session.text)
    return Outcome(session, found[-1] if found else "", transcript,
                   status if isinstance(status, str) else "")


def _time_limit_s(ctx: RunContext, settings: AgentSettings) -> int:
    return int(max(60, min(settings.time_limit_minutes, ctx.minutes_left()) * 60))


def _idle_limit_s(settings: AgentSettings) -> int:
    return int(settings.idle_minutes * 60)


def run_in_container(ctx: RunContext, agent: AgentType, *, label: str, prompt: str,
                     workdir: str, clone: list[dict], extra_env: dict[str, str] | None = None) -> Outcome:
    settings = ctx.cfg.agents.get(agent.name, AgentSettings())
    agent_dir = ctx.run_dir / label
    (agent_dir / "out").mkdir(parents=True, exist_ok=True)
    spec, names = _launch_spec(ctx, agent, settings, workdir=workdir, clone=clone,
                               extra_env=extra_env or {})
    (agent_dir / "launch.json").write_text(json.dumps(spec, indent=2))
    (agent_dir / "prompt.md").write_text(prompt)
    transcript = ctx.run_dir / f"{label}.jsonl"
    status = _container_session(ctx, label, agent_dir, names, transcript,
                                _time_limit_s(ctx, settings), _idle_limit_s(settings))
    return _outcome(ctx, transcript, status)


def _container_session(ctx: RunContext, label: str, agent_dir: Path, names: list[str],
                       transcript: Path, timeout_s: int, idle_s: int = 0) -> int | str:
    """Run one agent container session, then collect its refreshed login."""
    state = ctx.provider.state_dir
    with ctx.secrets.on_tmpfs(names) as secrets_dir, \
            tempfile.TemporaryDirectory(prefix="factory-state-", dir="/dev/shm") as keep:
        status = containers.run_agent(ctx.cfg, name=f"factory-{label}", run_dir=agent_dir,
                                      secrets_dir=secrets_dir, transcript=transcript,
                                      timeout_s=timeout_s, idle_s=idle_s, state_dir=(Path(keep), f"/root/{state}"))

        def read(rel: str) -> str | None:
            # rel is under $HOME (/root); the state directory is mounted from `keep`.
            path = Path(keep) / Path(rel).relative_to(state)
            return path.read_text() if path.exists() else None
        collect_credentials(ctx, read)
    return status


def _indent(text: str) -> str:
    """Indent a file for a YAML block (`content: |`) in cloud-init's write_files."""
    return "\n".join("      " + line if line else "" for line in text.splitlines())


def sandbox_user_data(cfg: Config, repo: Repo) -> str:
    selinux = cfg.sandbox.get("selinux", "permissive")
    return seed.template(
        "session-user-data.yaml", VM_NAME=repo.vm_name, FQDN=repo.fqdn,
        SVC_USER=repo.svc_user, SVC_UID=str(repo.svc_uid), SVC_GID=str(repo.svc_gid),
        HTTPD_CONF=_indent(seed.template("httpd-host.conf", FQDN=repo.fqdn)),
        HTTPD_SSL_CONF=_indent(seed.template("httpd-ssl.conf")),
        TIMEZONE=cfg.sandbox.get("timezone", "America/Los_Angeles"),
        SELINUX=selinux, SETENFORCE="1" if selinux == "enforcing" else "0")


def open_sandbox(cfg: Config, repo: Repo, name: str, keep_console: Path | None = None) -> SandboxVM:
    """A (not yet started) sandbox VM for repo: a stand-in for its production
    host, or for a generic repo, a VM with the made-up identity from config."""
    return SandboxVM(
        name=name, disk=base_image.ensure(cfg),
        session_dir=Path(tempfile.mkdtemp(prefix=f"{name}-", dir="/dev/shm")),
        scratch_dir=cfg.state("scratch"), cpus=cfg.sandbox["cpus"],
        memory_mb=cfg.sandbox["memory_mb"], user_data=sandbox_user_data(cfg, repo),
        boot_timeout_s=cfg.sandbox["boot_timeout_minutes"] * 60, keep_console=keep_console)


def run_in_sandbox(ctx: RunContext, agent: AgentType, *, label: str, prompt: str,
                   repo: Repo, extra_env: dict[str, str] | None = None) -> Outcome:
    settings = ctx.cfg.agents.get(agent.name, AgentSettings())
    workdir = f"/root/{repo.name}"
    spec, names = _launch_spec(ctx, agent, settings, workdir=workdir,
                               clone=[{"repo": repo.github, "dest": workdir}],
                               extra_env={"FACTORY_SANDBOX": "1", **(extra_env or {})})
    transcript = ctx.run_dir / f"{label}.jsonl"
    (ctx.run_dir / f"{label}.prompt.md").write_text(prompt)

    with open_sandbox(ctx.cfg, repo, f"factory-{label}",
                      keep_console=ctx.run_dir / f"{label}.console.log") as vm:
        # Everything goes to /run (a tmpfs in the VM), so secrets never touch its disk.
        vm.put(containers.AGENT_ENTRY.read_bytes(), "/run/factory/agent-entry.py", "700")
        vm.put(json.dumps(spec, indent=2).encode(), "/run/factory/launch.json")
        vm.put(prompt.encode(), "/run/factory/prompt.md")
        for name, value in ctx.secrets.subset(names).items():
            vm.put(value.encode(), f"/run/factory-secrets/{name}")
        status = vm.run_streaming("python3 /run/factory/agent-entry.py run /run/factory/launch.json",
                                  transcript, timeout_s=_time_limit_s(ctx, settings),
                                  idle_s=_idle_limit_s(settings))

        def read(rel: str) -> str | None:
            r = vm.ssh(f"cat /root/{rel}", check=False, timeout=60)
            return r.stdout if r.returncode == 0 else None
        collect_credentials(ctx, read)
    return _outcome(ctx, transcript, status)


def health_check(ctx: RunContext) -> SessionResult:
    """Run a one-line session in the agent container to prove the login works."""
    d = ctx.run_dir / "health-check"
    d.mkdir(parents=True, exist_ok=True)
    (d / "prompt.md").write_text("Reply with exactly: OK\n")
    spec = ctx.provider.health_check_spec("/run/factory/prompt.md")
    spec.update(secrets_dir="/run/factory-secrets", secrets_env={})
    (d / "launch.json").write_text(json.dumps(spec, indent=2))
    transcript = ctx.run_dir / "health-check.jsonl"
    _container_session(ctx, "health-check", d, sorted(ctx.provider.credential_files().values()),
                       transcript, timeout_s=300)
    return ctx.provider.read_result(transcript)

