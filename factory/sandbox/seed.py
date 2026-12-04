"""cloud-init "NoCloud" seed ISOs.

A fresh cloud image configures itself on first boot from cloud-init data.
The NoCloud way to supply it is a small ISO labelled "cidata" holding two
files, user-data and meta-data; qemu attaches it as a second disk.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from ..config import FACTORY_ROOT

TEMPLATES = FACTORY_ROOT / "templates" / "sandbox"


def template(name: str, **values: str) -> str:
    """Read templates/sandbox/<name> and replace each @KEY@ with values["KEY"]."""
    text = (TEMPLATES / name).read_text()
    for key, value in values.items():
        text = text.replace(f"@{key}@", value)
    return text


def make_iso(directory: Path, *, user_data: str, instance_id: str, hostname: str) -> Path:
    src = directory / "seed"
    src.mkdir(exist_ok=True)
    (src / "user-data").write_text(user_data)
    (src / "meta-data").write_text(f"instance-id: {instance_id}\nlocal-hostname: {hostname}\n")
    iso = directory / "seed.iso"
    subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-output", str(iso),
                    "-volid", "cidata", "-joliet", "-rock", str(src)], check=True)
    return iso
