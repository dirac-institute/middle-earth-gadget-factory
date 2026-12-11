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
import os
import subprocess
from pathlib import Path

from . import watch
from .config import FACTORY_ROOT, Config

log = logging.getLogger(__name__)

AGENT_IMAGE_DIR = FACTORY_ROOT / "images" / "agent"
AGENT_ENTRY = AGENT_IMAGE_DIR / "agent-entry.py"


# podman build stacks an overlay filesystem over its scratch copy of the
# build context, in $TMPDIR (default /var/tmp). In here /var/tmp is on the
# controller container's own overlay, which can't hold another overlay, so
# point it at the image-storage volume, which is on the host's real disk.
PODMAN_TMPDIR = Path("/var/lib/containers/tmp")


def _podman(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    PODMAN_TMPDIR.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "TMPDIR": str(PODMAN_TMPDIR)}
    return subprocess.run(["podman", *args], env=env, **kwargs)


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
    if _podman(["image", "exists", tag]).returncode == 0:
        return tag
    log.info("building agent image %s", tag)
    _podman(["build", "-t", tag, "--build-arg", f"CLAUDE_CODE_VERSION={cfg.claude_code_version}",
             str(AGENT_IMAGE_DIR)], check=True)
    # Old agent images are dead weight: remove other tags of this image, and
    # anything left untagged.
    old = _podman(["image", "ls", "--format", "{{.Repository}}:{{.Tag}}",
                   "localhost/gadget-factory-agent"], capture_output=True, text=True)
    for other in old.stdout.split():
        if other != tag:
            _podman(["rmi", other], capture_output=True)
    _podman(["image", "prune", "-f"], capture_output=True)
    return tag


def run_agent(cfg: Config, *, name: str, run_dir: Path, secrets_dir: Path,
              transcript: Path, timeout_s: int, idle_s: int = 0,
              state_dir: tuple[Path, str] | None = None,
              interactive_argv: list[str] | None = None) -> int | str:
    """Run agent-entry.py with run_dir/launch.json; save stdout to transcript.

    run_dir is mounted at /run/factory and must hold launch.json and the
    prompt; secrets_dir (on tmpfs) is mounted read-only at /run/factory-secrets.
    state_dir, (host directory, path in the container), keeps the agent
    runtime's state directory after the container is gone, so the controller
    can collect a refreshed login from it.
    Returns the exit status, or watch.TIMEOUT / watch.IDLE if it was stopped
    for running too long or for going quiet (see watch.wait).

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
        return watch.wait(proc, transcript, timeout_s=timeout_s, idle_s=idle_s,
                          stop=lambda: subprocess.run(["podman", "stop", "-t", "30", name],
                                                      capture_output=True))
