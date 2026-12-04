"""Secrets: read from the secrets directory, held in memory, handed to agents.

The secrets directory holds one plaintext file per secret (see SECRETS.md),
so a person with the right unix account can read or replace any of them.
The controller reads them into memory at the start of each run. When an
agent needs some, they are written to a fresh directory on a tmpfs (memory,
never disk) and removed when the agent finishes; for a sandbox VM they are
piped over SSH into the VM's own tmpfs.

Each agent gets only the secrets it is listed as needing (least privilege).
"""
from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
from pathlib import Path

# The file names in the secrets directory, and what each one is.
KNOWN = {
    "github-token": "GitHub fine-grained token: Contents, Issues, Pull requests read/write",
    "claude-oauth-token": "long-lived Claude token from `claude setup-token`",
    "anthropic-api-key": "Anthropic API key (alternative to claude-oauth-token)",
    "slack-webhook-url": "Slack incoming webhook URL for notifications",
}

# A tmpfs that exists in every container and VM we run in.
TMPFS = Path("/dev/shm")


class MissingSecret(Exception):
    pass


class Secrets:
    def __init__(self, values: dict[str, str], mtimes: dict[str, float]):
        self._values = values
        self._mtimes = mtimes

    @classmethod
    def load(cls, directory: Path) -> "Secrets":
        values, mtimes = {}, {}
        if directory.is_dir():
            for p in directory.iterdir():
                if p.is_file() and not p.name.startswith("."):
                    values[p.name] = p.read_text().strip()
                    mtimes[p.name] = p.stat().st_mtime
        return cls(values, mtimes)

    def has(self, name: str) -> bool:
        return bool(self._values.get(name))

    def get(self, name: str) -> str:
        if not self.has(name):
            raise MissingSecret(f"secret '{name}' is missing ({KNOWN.get(name, 'see SECRETS.md')})")
        return self._values[name]

    def age_days(self, name: str) -> float:
        return (time.time() - self._mtimes.get(name, time.time())) / 86400

    def subset(self, names: list[str]) -> dict[str, str]:
        return {n: self.get(n) for n in names}

    @contextlib.contextmanager
    def on_tmpfs(self, names: list[str]):
        """Write the named secrets to a private tmpfs directory; yield its path.

        The directory is mode 700 and its files 600, and it is removed on exit.
        """
        d = Path(tempfile.mkdtemp(prefix="factory-secrets-", dir=TMPFS))
        try:
            for name, value in self.subset(names).items():
                fd = os.open(d / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(value)
            yield d
        finally:
            shutil.rmtree(d, ignore_errors=True)
