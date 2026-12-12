"""What the factory is doing right now, as small files in the state directory.

Files, so that every process can see them: the scheduler (which holds the
Slack daemon) and `factoryctl run-now`, which runs in a separate process.

    current-run.json   the run going now: id, kind, start time, and the agent
                       session in progress (agent, item, start time)
    last-run.json      the last run that finished: id, kind, end time, outcome
    stop-requested     present while someone has asked the run going now to
                       stop after its current session (Slack's `stop`)

cycle.run() writes them; the Slack daemon's `status` and `stop` read and
write them. The stop request is cleared when a run starts and when it ends,
so it only ever applies to the run that was going when it was made.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .config import Config

CURRENT = "current-run.json"
LAST = "last-run.json"
STOP = "stop-requested"


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict) -> None:
    # Write then rename, so a reader never sees half a file.
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def begin(cfg: Config, run_id: str, kind: str) -> None:
    (cfg.state() / STOP).unlink(missing_ok=True)
    _write(cfg.state() / CURRENT, {"run_id": run_id, "kind": kind, "started": time.time(),
                                   "session": None})


def session(cfg: Config, agent: str, item: str = "") -> None:
    """An agent session is starting in the current run (item: owner/repo#N, if any)."""
    cur = current(cfg)
    if cur is not None:
        cur["session"] = {"agent": agent, "item": item, "started": time.time()}
        _write(cfg.state() / CURRENT, cur)


def end(cfg: Config, outcome: str) -> None:
    cur = current(cfg) or {}
    _write(cfg.state() / LAST, {"run_id": cur.get("run_id", "?"), "kind": cur.get("kind", "?"),
                                "ended": time.time(), "outcome": outcome})
    (cfg.state() / CURRENT).unlink(missing_ok=True)
    (cfg.state() / STOP).unlink(missing_ok=True)


def current(cfg: Config) -> dict | None:
    return _read(cfg.state() / CURRENT)


def last(cfg: Config) -> dict | None:
    return _read(cfg.state() / LAST)


def request_stop(cfg: Config, by: str) -> None:
    (cfg.state() / STOP).write_text(by)


def stop_requested(cfg: Config) -> str:
    """Who asked the current run to stop ("" if nobody)."""
    try:
        return (cfg.state() / STOP).read_text() or "someone"
    except OSError:
        return ""
