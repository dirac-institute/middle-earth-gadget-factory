#!/usr/bin/env python3
"""Start one agent session inside its sandbox (agent container or sandbox VM).

The controller copies this file, a launch spec (launch.json) and the prompt
into the sandbox, puts the secrets the agent needs in a tmpfs directory
there, and runs:

    python3 agent-entry.py run /run/factory/launch.json

This script knows nothing about any particular AI runtime: it follows the
spec, which the controller's provider (factory/providers/) wrote.

    secrets_dir   directory of secret files (tmpfs)
    secrets_env   {ENV_VAR: secret file name}: secrets given to the agent as env vars
    env           {ENV_VAR: value}: other env vars
    home_files    {path under $HOME: JSON value}: config files to write
    home_secret_files
                  {path under $HOME: secret file name}: secrets the runtime reads
                  from a file (a login), copied there with mode 600. The
                  controller collects them again after the session, in case
                  the runtime refreshed them.
    git           {"name": ..., "email": ...}: git author; also sets up GitHub
                  HTTPS auth from GH_TOKEN
    clone         [{"repo": "owner/name", "dest": "/path"}]: repos to clone first
    guard         [{"pattern": regex, "message": text}]: shell commands the
                  agent may not run (see "guard" below)
    workdir       where the agent runs
    stdin_file    file given to the agent on stdin (the prompt)
    argv          the command that runs the agent

The agent's output goes to this script's stdout, which the controller saves.

Helper subcommands, used by the agent, git and the agent runtime:

    python3 agent-entry.py notify "message"    post to Slack (if the agent was given the webhook)
    python3 agent-entry.py git-credential get  git credential helper (GitHub token from GH_TOKEN)
    python3 agent-entry.py guard               pre-command check: reads the command the agent
                                               is about to run (JSON on stdin), refuses it
                                               (exit status 2, reason on stderr) if it matches
                                               a guard pattern
"""
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve()


def log(msg):
    # stderr, so it doesn't mix with the agent's JSON output on stdout.
    print(f"agent-entry: {msg}", file=sys.stderr, flush=True)


def run(spec_path):
    spec = json.loads(Path(spec_path).read_text())
    env = dict(os.environ)
    env.update(spec.get("env", {}))
    # The guard runs as a child of the agent runtime, so it finds its rules
    # in the environment the runtime was started with.
    env["FACTORY_GUARD"] = json.dumps(spec.get("guard", []))

    secrets_dir = Path(spec.get("secrets_dir", "/run/factory-secrets"))
    for var, name in spec.get("secrets_env", {}).items():
        env[var] = (secrets_dir / name).read_text().strip()

    home = Path(env.get("HOME", "/root"))
    for rel, value in spec.get("home_files", {}).items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + "\n")
        path.chmod(0o600)

    for rel, name in spec.get("home_secret_files", {}).items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((secrets_dir / name).read_text())
        path.chmod(0o600)

    git = spec.get("git")
    if git:
        def gitcfg(*args):
            subprocess.run(["git", "config", "--global", *args], check=True, env=env)
        gitcfg("user.name", git["name"])
        gitcfg("user.email", git["email"])
        gitcfg("credential.https://github.com.helper", f"!python3 {HERE} git-credential")

    for c in spec.get("clone", []):
        dest = Path(c["dest"])
        if dest.exists():
            log(f"{dest} exists; not cloning")
            continue
        log(f"cloning {c['repo']} into {dest}")
        r = subprocess.run(["git", "clone", "-q", f"https://github.com/{c['repo']}.git", str(dest)],
                           env=env)
        if r.returncode != 0:
            # Carry on: the agent can see the clone is missing and say so.
            log(f"could not clone {c['repo']} (status {r.returncode})")

    log(f"starting agent in {spec['workdir']}")
    with open(spec["stdin_file"]) as stdin:
        proc = subprocess.run(spec["argv"], cwd=spec["workdir"], env=env, stdin=stdin)
    log(f"agent exited with status {proc.returncode}")
    return proc.returncode


def git_credential(op):
    # git calls helpers with "get", "store" or "erase"; only "get" matters.
    if op == "get" and os.environ.get("GH_TOKEN"):
        print("username=x-access-token")
        print("password=" + os.environ["GH_TOKEN"])
    return 0


def guard():
    """Decide whether the agent may run a shell command.

    The agent runtime calls this before each command, with JSON on stdin
    (Claude Code's PreToolUse hook input: tool_name, tool_input.command).
    Exit status 0 lets the command run; 2 refuses it, and what we print on
    stderr is shown to the agent as the reason.
    """
    try:
        rules = json.loads(os.environ["FACTORY_GUARD"])
        event = json.load(sys.stdin)
    except (KeyError, ValueError) as e:
        # Fail closed: with no rules to check against, nothing runs.
        print(f"factory guard is misconfigured ({e}); refusing all commands", file=sys.stderr)
        return 2
    command = (event.get("tool_input") or {}).get("command") or ""
    for rule in rules:
        if re.search(rule["pattern"], command):
            print(rule["message"], file=sys.stderr)
            return 2
    return 0


def notify(text):
    url = os.environ.get("FACTORY_SLACK_WEBHOOK")
    who = os.environ.get("FACTORY_AGENT_NAME", "agent")
    if not url:
        print("Slack isn't available to this agent; say it in GitHub instead.", file=sys.stderr)
        return 1
    body = json.dumps({"text": f":robot_face: *Factory {who}*: {text}"}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20):
        pass
    print("sent")
    return 0


def main(argv):
    if len(argv) >= 2 and argv[0] == "run":
        return run(argv[1])
    if len(argv) >= 2 and argv[0] == "git-credential":
        return git_credential(argv[1])
    if argv == ["guard"]:
        return guard()
    if len(argv) >= 2 and argv[0] == "notify":
        return notify(" ".join(argv[1:]))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
