"""Run an agent in a container of the agent image.

The controller runs its own podman inside the controller container, so
agent containers (and their image storage) live and die with it: stopping
the controller container stops every agent too. Agent containers share the
controller's network namespace (--network host here means the controller's,
not the VM host's).
"""
from __future__ import annotations

import hashlib
import logging
import subprocess
from pathlib import Path

from .config import FACTORY_ROOT, Config

log = logging.getLogger(__name__)

AGENT_IMAGE_DIR = FACTORY_ROOT / "images" / "agent"
AGENT_ENTRY = AGENT_IMAGE_DIR / "agent-entry.py"


def _tree_hash(directory: Path, extra: str) -> str:
    h = hashlib.sha256(extra.encode())
    for p in sorted(directory.rglob("*")):
        if p.is_file():
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


def agent_image_tag(cfg: Config) -> str:
    return f"localhost/gadget-factory-agent:{_tree_hash(AGENT_IMAGE_DIR, cfg.claude_code_version)}"


def ensure_agent_image(cfg: Config) -> str:
    tag = agent_image_tag(cfg)
    if subprocess.run(["podman", "image", "exists", tag]).returncode == 0:
        return tag
    log.info("building agent image %s", tag)
    subprocess.run(["podman", "build", "-t", tag,
                    "--build-arg", f"CLAUDE_CODE_VERSION={cfg.claude_code_version}",
                    str(AGENT_IMAGE_DIR)], check=True)
    # Old agent images are dead weight; prune anything untagged.
    subprocess.run(["podman", "image", "prune", "-f"], capture_output=True)
    return tag


def run_agent(cfg: Config, *, name: str, run_dir: Path, secrets_dir: Path,
              transcript: Path, timeout_s: int, state_dir: tuple[Path, str] | None = None,
              interactive_argv: list[str] | None = None) -> int | None:
    """Run agent-entry.py with run_dir/launch.json; save stdout to transcript.

    run_dir is mounted at /run/factory and must hold launch.json and the
    prompt; secrets_dir (on tmpfs) is mounted read-only at /run/factory-secrets.
    state_dir, (host directory, path in the container), keeps the agent
    runtime's state directory after the container is gone, so the controller
    can collect a refreshed login from it.
    Returns the exit status, or None if it was stopped for running too long.

    With interactive_argv, run that command on the terminal instead (for
    `factoryctl login`), with no launch spec and no transcript.
    """
    image = ensure_agent_image(cfg)
    (run_dir / "agent-entry.py").write_bytes(AGENT_ENTRY.read_bytes())
    # label=disable: the controller runs privileged, without SELinux
    # separation, so there are no labels to give these mounts.
    cmd = ["podman", "run", "--rm", "--name", name, "--network", "host",
           "--security-opt", "label=disable",
           "-v", f"{run_dir}:/run/factory",
           "-v", f"{secrets_dir}:/run/factory-secrets:ro"]
    if state_dir:
        cmd += ["-v", f"{state_dir[0]}:{state_dir[1]}"]
    if interactive_argv:
        return subprocess.run(cmd[:3] + ["-it"] + cmd[3:] + [image, *interactive_argv]).returncode
    cmd += [image, "python3", "/run/factory/agent-entry.py", "run", "/run/factory/launch.json"]
    log.info("starting agent container %s", name)
    with open(transcript, "wb") as out:
        proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT)
        try:
            return proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            log.warning("agent container %s hit its time limit; stopping it", name)
            subprocess.run(["podman", "stop", "-t", "30", name], capture_output=True)
            proc.wait()
            return None
