"""The work queue: the prioritization agent's ranked list of what to work on.

The prioritization agent writes it as markdown (queue.md in its output
directory). The controller takes the work from it, in order, and publishes
it to the queue issue on GitHub so the maintainer can read it and argue with
it there.

Only numbered lines that start with an owner/repo#N reference are queue
entries; everything else in the file is commentary for people:

    1. dirac-institute/middle-earth-ztf#12 — cost S — fixes the broken nightly tarball link
    2. dirac-institute/middle-earth-gadget-monitor#40 — cost M — review feedback to address
"""
from __future__ import annotations

import re
from dataclasses import dataclass

ENTRY = re.compile(r"^\s*(\d+)\.\s+([\w.-]+/[\w.-]+)#(\d+)\b\s*(.*)$")


@dataclass
class Entry:
    rank: int
    repo: str
    number: int
    note: str

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"


def parse(text: str) -> list[Entry]:
    entries = []
    for line in text.splitlines():
        m = ENTRY.match(line)
        if m:
            note = m.group(4).lstrip("—-: ").strip()
            entries.append(Entry(int(m.group(1)), m.group(2), int(m.group(3)), note))
    entries.sort(key=lambda e: e.rank)
    return entries
