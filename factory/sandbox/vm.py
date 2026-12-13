"""A sandbox VM: a throwaway Rocky Linux VM run with qemu-kvm.

qemu runs inside the controller container, as a child of the controller.
The VM's network is qemu "user mode" networking: the VM can reach the
internet (to install packages, pull images, use GitHub and the Claude API),
and the only way in is an SSH port forwarded to the controller's loopback.
Because the controller container has its own network namespace, the VM
can't reach services listening on the VM host's loopback either. qemu runs
with the group egress.SANDBOX_GID, which the firewall rules loaded there
(egress.py, config/egress.toml) match to keep the VM off private and
campus networks.

In a normal session the disk is the shared base image opened with
snapshot=on: qemu sends every write to a temporary file (in the scratch
directory) and deletes it when it exits, so the base image is never
changed and nothing the session did survives it.
"""
from __future__ import annotations

import logging
import shlex
import shutil
import socket
import subprocess
import time
from pathlib import Path, PurePosixPath

from .. import egress, watch
from . import seed

log = logging.getLogger(__name__)

QEMU = "/usr/libexec/qemu-kvm"
SSH_OPTS = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]


class SandboxError(Exception):
    pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SandboxVM:
    """Use as a context manager: the VM is gone (and its writes with it) on exit.

        with SandboxVM(...) as vm:
            vm.ssh("uname -a")
    """

    def __init__(self, *, name: str, disk: Path, session_dir: Path, scratch_dir: Path,
                 cpus: int, memory_mb: int, user_data: str, snapshot: bool = True,
                 boot_timeout_s: int = 600, keep_console: Path | None = None):
        self.name = name
        self.disk = disk
        self.dir = session_dir          # seed ISO, SSH key, console log (tmpfs preferred)
        self.scratch = scratch_dir      # where qemu puts the temporary write file
        self.cpus = cpus
        self.memory_mb = memory_mb
        self.user_data_template = user_data
        self.snapshot = snapshot
        self.boot_timeout_s = boot_timeout_s
        self.keep_console = keep_console   # copy the console log here when done
        self.port = _free_port()
        self.key = self.dir / "id_ed25519"
        self.console_log = self.dir / "console.log"
        self.proc: subprocess.Popen | None = None

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def __enter__(self) -> "SandboxVM":
        try:
            self.start()
        except BaseException:
            self.destroy()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.destroy()

    def start(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", self.name,
                        "-f", str(self.key)], check=True)
        pubkey = (self.dir / "id_ed25519.pub").read_text().strip()
        iso = seed.make_iso(self.dir, user_data=self.user_data_template.replace("@SSH_PUBKEY@", pubkey),
                            instance_id=self.name, hostname=self.name)

        drive = f"file={self.disk},if=virtio,format=qcow2,discard=unmap"
        if self.snapshot:
            drive += ",snapshot=on"
        cmd = [QEMU, "-name", self.name,
               "-machine", "q35,accel=kvm", "-cpu", "host",
               "-smp", str(self.cpus), "-m", str(self.memory_mb),
               "-display", "none", "-vga", "none", "-monitor", "none",
               "-serial", f"file:{self.console_log}",
               "-drive", drive,
               "-drive", f"file={iso},if=virtio,format=raw,readonly=on",
               "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{self.port}-:22",
               "-device", "virtio-net-pci,netdev=n0",
               "-device", "virtio-rng-pci"]
        log.info("starting VM %s (ssh port %d)", self.name, self.port)
        # TMPDIR tells qemu where to put the snapshot=on write file. The
        # group is what the egress rules match on; qemu stays uid root, so
        # it can still open /dev/kvm and the disk files.
        self.proc = subprocess.Popen(cmd, env={"TMPDIR": str(self.scratch), "PATH": "/usr/bin:/bin"},
                                     group=egress.SANDBOX_GID,
                                     stdout=subprocess.DEVNULL, stderr=open(self.dir / "qemu.log", "wb"))
        self._wait_for_boot()

    def _wait_for_boot(self) -> None:
        deadline = time.monotonic() + self.boot_timeout_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise SandboxError(f"qemu exited ({self.proc.returncode}): "
                                   + (self.dir / "qemu.log").read_text()[-2000:])
            if self.ssh("true", check=False, timeout=15).returncode == 0:
                break
            time.sleep(5)
        else:
            raise SandboxError(f"VM {self.name} didn't answer SSH within {self.boot_timeout_s}s; "
                               f"console tail:\n{self.console_tail()}")
        # SSH answers before cloud-init has finished setting the VM up.
        r = self.ssh("cloud-init status --wait --long", check=False,
                     timeout=max(60, int(deadline - time.monotonic())))
        if r.returncode not in (0, 2):  # 2: finished with recoverable errors (warnings)
            # The status only says which module failed; the output log says why.
            out = self.ssh("tail -n 40 /var/log/cloud-init-output.log", check=False, timeout=60)
            raise SandboxError(f"cloud-init failed in {self.name}:\n{r.stdout}{r.stderr}\n"
                               f"--- end of /var/log/cloud-init-output.log:\n{out.stdout}")
        log.info("VM %s is up", self.name)

    def shutdown(self, timeout_s: int = 300, command: str = "systemctl poweroff") -> bool:
        """Clean poweroff from inside. True if qemu exited by itself.

        `command` must end by powering the VM off.
        """
        if not self.proc or self.proc.poll() is not None:
            return True
        # The connection drops as the VM goes down, so its status means nothing.
        self.ssh(command, check=False, timeout=60)
        try:
            self.proc.wait(timeout=timeout_s)
            return True
        except subprocess.TimeoutExpired:
            return False

    def destroy(self) -> None:
        """Stop the VM however necessary and remove its session files."""
        if self.proc and self.proc.poll() is None:
            if self.snapshot:
                self.proc.kill()       # nothing to save; writes are thrown away anyway
            elif not self.shutdown(timeout_s=120):
                self.proc.kill()
            self.proc.wait()
        if self.keep_console and self.console_log.exists():
            shutil.copyfile(self.console_log, self.keep_console)
        shutil.rmtree(self.dir, ignore_errors=True)

    def console_tail(self, n: int = 40) -> str:
        try:
            return "\n".join(self.console_log.read_text(errors="replace").splitlines()[-n:])
        except OSError:
            return "(no console log)"

    # ── talking to the VM ────────────────────────────────────────────────────

    def _ssh_cmd(self, command: str) -> list[str]:
        return ["ssh", *SSH_OPTS, "-i", str(self.key), "-p", str(self.port), "root@127.0.0.1", command]

    def ssh(self, command: str, *, check: bool = True, timeout: int | None = 600,
            stdin: bytes | None = None) -> subprocess.CompletedProcess:
        r = subprocess.run(self._ssh_cmd(command), input=stdin, capture_output=True, timeout=timeout)
        r.stdout = r.stdout.decode(errors="replace")
        r.stderr = r.stderr.decode(errors="replace")
        if check and r.returncode != 0:
            raise SandboxError(f"in VM: {command!r} failed ({r.returncode}): {r.stderr[-2000:]}")
        return r

    def put(self, data: bytes, remote_path: str, mode: str = "600") -> None:
        """Write data to a file in the VM, through SSH's stdin (no temp files)."""
        path = PurePosixPath(remote_path)
        self.ssh(f"mkdir -p {shlex.quote(str(path.parent))} && umask 077 && "
                 f"cat > {shlex.quote(str(path))} && chmod {mode} {shlex.quote(str(path))}",
                 stdin=data)

    def run_streaming(self, command: str, out_path: Path, timeout_s: int,
                      idle_s: int = 0) -> int | str:
        """Run a command, saving stdout+stderr to out_path. Returns its exit
        status, or watch.TIMEOUT / watch.IDLE if it was stopped (watch.wait)."""
        with open(out_path, "wb") as out:
            proc = subprocess.Popen(self._ssh_cmd(command), stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL)
            # Killing ssh ends the session; the VM is thrown away right after.
            return watch.wait(proc, out_path, timeout_s=timeout_s, idle_s=idle_s, stop=proc.kill)
