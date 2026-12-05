"""The work queue: the Ready column of the kanban board, top first.

The prioritization agent ranks the work by putting cards in Ready in order
(board.json; board.py applies it), and the maintainer steers by dragging
cards. The controller reads the queue from the board before each coding
session, so a card dragged to the top during a run is worked next.

Each entry carries the prioritizer's note for its card ("why this, why
now"), which the coding agent is shown.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import board


@dataclass
class Entry:
    repo: str
    number: int
    note: str

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"


def from_board(cards: list[board.Card], notes: dict[str, str]) -> list[Entry]:
    """The open cards in Ready, in the board's order."""
    entries = []
    for c in board.ready(cards):
        repo, _, number = c.ref.partition("#")
        entries.append(Entry(repo, int(number), notes.get(c.ref.lower(), "")))
    return entries
