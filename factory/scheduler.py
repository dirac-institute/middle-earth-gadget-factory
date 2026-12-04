"""The scheduler: the controller container's main loop.

Checks every 30 seconds whether a scheduled run is due ([schedule] times in
config/factory.toml) and, if so, runs it to completion before looking again.
A slot that passed while the container was stopped is skipped unless it is
still within start_window_minutes.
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


def due_slot(cfg: Config, now: datetime, last_slot: str) -> str | None:
    """The slot ("YYYY-MM-DD HH:MM") to run now, or None."""
    window = timedelta(minutes=cfg.start_window_minutes)
    for hhmm in cfg.schedule_times:
        h, m = (int(x) for x in hhmm.split(":"))
        # Today's slot, and yesterday's in case its window runs past midnight.
        for days_back in (0, 1):
            slot = (now - timedelta(days=days_back)).replace(hour=h, minute=m, second=0, microsecond=0)
            key = slot.strftime("%Y-%m-%d %H:%M")
            if slot <= now < slot + window and key > last_slot:
                return key
    return None


def main(cfg: Config) -> None:
    state_file = cfg.state() / "scheduler.json"
    try:
        last_slot = json.loads(state_file.read_text())["last_slot"]
    except (OSError, ValueError, KeyError):
        last_slot = ""
    log.info("scheduler started; runs at %s (local time); last run slot: %s",
             ", ".join(cfg.schedule_times), last_slot or "none")
    while True:
        slot = due_slot(cfg, datetime.now(), last_slot)
        if slot:
            # Record the slot first, so a crash mid-run doesn't start it again.
            last_slot = slot
            state_file.write_text(json.dumps({"last_slot": slot}))
            log.info("starting the run for slot %s", slot)
            cycle.run(cfg)
        time.sleep(TICK_S)
