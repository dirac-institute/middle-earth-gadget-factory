"""The scheduler: the controller container's main loop.

Every 30 seconds, checks whether a scheduled run is due and, if so, runs it
to completion before looking again (so runs never overlap). The times come
from [schedule] in config/factory.toml, one list per kind of run (see
cycle.py): session_times, prioritize_times, login_check_times.

A slot that passed while the container was stopped is skipped unless it is
still within start_window_minutes.

Between runs, every board_sync_minutes, it also syncs the kanban board
(cycle.board_sync: no agent, just GitHub API calls).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta

from . import cycle
from .config import Config

log = logging.getLogger(__name__)

TICK_S = 30


def due(cfg: Config, now: datetime, last: dict[str, str]) -> tuple[str, str] | None:
    """(kind, slot) of a run to start now, or None.

    last maps each kind to the slot ("YYYY-MM-DD HH:MM") it last ran for.
    """
    window = timedelta(minutes=cfg.start_window_minutes)
    for kind in cycle.KINDS:     # in priority order, if two are due at once
        for hhmm in cfg.schedule_times.get(kind, []):
            h, m = (int(x) for x in hhmm.split(":"))
            # Today's slot, and yesterday's in case its window runs past midnight.
            for days_back in (0, 1):
                slot = (now - timedelta(days=days_back)).replace(
                    hour=h, minute=m, second=0, microsecond=0)
                key = slot.strftime("%Y-%m-%d %H:%M")
                if slot <= now < slot + window and key > last.get(kind, ""):
                    return kind, key
    return None


def main(cfg: Config) -> None:
    state_file = cfg.state() / "scheduler.json"
    try:
        last = json.loads(state_file.read_text())
    except (OSError, ValueError):
        last = {}
    for kind in cycle.KINDS:
        log.info("scheduler: %s at %s (local time)", kind,
                 ", ".join(cfg.schedule_times.get(kind, [])) or "never")
    next_sync = 0.0
    while True:
        found = due(cfg, datetime.now(), last)
        if found:
            kind, slot = found
            # Record the slot first, so a crash mid-run doesn't start it again.
            last[kind] = slot
            state_file.write_text(json.dumps(last))
            log.info("starting the %s run for %s", kind, slot)
            cycle.run(cfg, kind)
        if cfg.project and cfg.board_sync_minutes and time.monotonic() >= next_sync:
            next_sync = time.monotonic() + cfg.board_sync_minutes * 60
            cycle.board_sync(cfg)
        time.sleep(TICK_S)
