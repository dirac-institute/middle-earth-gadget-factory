"""The sandbox base image: a Rocky Linux cloud image with the tools installed.

Built once, then shared read-only by every sandbox session (each session's
writes go to a throwaway file; see vm.py). It's rebuilt automatically when
anything that goes into it changes: the upstream image, the install steps
below, install-agent-tools.sh, or the Claude Code version. The name of the
image file includes a hash of all of those.

Build steps:
  1. download the upstream cloud image and check its SHA256;
  2. copy it to a working disk and grow that to [sandbox] disk_gb;
  3. boot it, then over SSH: install production-like host packages and the
     agent tools, and wipe the per-machine identity (cloud-init state,
     machine-id, SSH host keys) so each session boots as a new machine;
  4. power off, and compress the disk into the final base image;
  5. delete the download, the working disk and any older base image.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from ..config import FACTORY_ROOT, Config
from . import seed
from .vm import SandboxError, SandboxVM

log = logging.getLogger(__name__)

INSTALL_TOOLS = FACTORY_ROOT / "images" / "agent" / "install-agent-tools.sh"

# Packages a production host has before any service repo's init.sh runs:
# podman (IT's standard VM build), Apache with mod_ssl (IT's reverse proxy),
# and the NFS client. Change this list and the base image is rebuilt.
HOST_PACKAGES = ["podman", "podman-compose", "httpd", "mod_ssl", "nfs-utils",
                 "policycoreutils-python-utils", "rsync", "cronie"]

STEPS = [
    "dnf install -y epel-release",
    "dnf install -y " + " ".join(HOST_PACKAGES),
    "CLAUDE_CODE_VERSION={version} bash /root/install-agent-tools.sh",
    "rm -f /root/install-agent-tools.sh",
    "dnf clean all",
    "fstrim -av",   # free the space of deleted files, so the image compresses well
]

# Run last, as one command that ends by powering off: it deletes the SSH
# key we got in with, so nothing can come after it. It makes the VM forget
# its identity (cloud-init state, machine-id, SSH host keys), so every
# session boots from the image as a new machine.
FORGET_AND_POWER_OFF = ("cloud-init clean --logs --machine-id --seed"
                        " && rm -f /etc/ssh/ssh_host_* /root/.ssh/authorized_keys"
                        " && sync && systemctl poweroff")


def _upstream_sha256(cfg: Config) -> str:
    with urllib.request.urlopen(cfg.sandbox["checksum_url"], timeout=30) as r:
        for line in r.read().decode().splitlines():
            if line.startswith("SHA256"):
                return line.rsplit("=", 1)[1].strip()
    raise SandboxError(f"no SHA256 line in {cfg.sandbox['checksum_url']}")


def _inputs_hash(cfg: Config, upstream_sha: str) -> str:
    h = hashlib.sha256()
    for part in (upstream_sha, cfg.claude_code_version, str(cfg.sandbox["disk_gb"]),
                 "\n".join(STEPS), FORGET_AND_POWER_OFF, "\n".join(HOST_PACKAGES)):
        h.update(part.encode() + b"\0")
    h.update(INSTALL_TOOLS.read_bytes())
    return h.hexdigest()[:12]


def _download(url: str, dest: Path, sha256: str) -> None:
    log.info("downloading %s", url)
    h = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as r, open(dest, "wb") as f:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != sha256:
        dest.unlink()
        raise SandboxError(f"checksum mismatch for {url}")


def ensure(cfg: Config) -> Path:
    """Path of an up-to-date base image, building it first if needed."""
    images = cfg.state("images")
    try:
        sha = _upstream_sha256(cfg)
    except Exception as e:  # noqa: BLE001 -- the mirror being down shouldn't stop a session
        existing = sorted(images.glob("base-*.qcow2"), key=lambda p: p.stat().st_mtime)
        if not existing:
            raise
        log.warning("couldn't check for a newer upstream image (%s); using %s", e, existing[-1].name)
        return existing[-1]
    base = images / f"base-{_inputs_hash(cfg, sha)}.qcow2"
    if base.exists():
        return base

    log.info("building sandbox base image %s (takes several minutes)", base.name)
    upstream = images / "upstream.qcow2.part"
    work = images / "work.qcow2.part"
    try:
        _download(cfg.sandbox["image_url"], upstream, sha)
        subprocess.run(["qemu-img", "convert", "-O", "qcow2", str(upstream), str(work)], check=True)
        subprocess.run(["qemu-img", "resize", str(work), f"{cfg.sandbox['disk_gb']}G"], check=True)
        upstream.unlink()

        session_dir = Path(tempfile.mkdtemp(prefix="factory-base-", dir="/dev/shm"))
        with SandboxVM(name="factory-base", disk=work, session_dir=session_dir,
                       scratch_dir=cfg.state("scratch"), cpus=cfg.sandbox["cpus"],
                       memory_mb=cfg.sandbox["memory_mb"], snapshot=False,
                       user_data=seed.template("base-user-data.yaml"),
                       boot_timeout_s=cfg.sandbox["boot_timeout_minutes"] * 60) as vm:
            vm.put(INSTALL_TOOLS.read_bytes(), "/root/install-agent-tools.sh", "700")
            for step in STEPS:
                step = step.format(version=cfg.claude_code_version)
                log.info("base image: %s", step)
                r = vm.ssh(step, check=False, timeout=3600)
                if r.returncode != 0:
                    raise SandboxError(f"base image step failed: {step}\n{r.stdout[-3000:]}{r.stderr[-3000:]}")
            log.info("base image: %s", FORGET_AND_POWER_OFF)
            if not vm.shutdown(command=FORGET_AND_POWER_OFF):
                raise SandboxError("base image VM didn't power off")

        # Compress into the final image (and drop the space the build freed).
        subprocess.run(["qemu-img", "convert", "-c", "-O", "qcow2", str(work), str(base) + ".part"],
                       check=True)
        Path(str(base) + ".part").rename(base)
    finally:
        for p in (upstream, work, Path(str(base) + ".part")):
            p.unlink(missing_ok=True)

    for old in images.glob("base-*.qcow2"):
        if old != base:
            log.info("removing old base image %s", old.name)
            old.unlink()
    return base


def free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1e9
