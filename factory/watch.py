"""Wait for an agent session, stopping it if it runs too long or goes quiet.

A session's stdout is its transcript: one stream-json event per line, so a
working session adds to it every few seconds to minutes. One that adds
nothing for a long time has stopped making progress (a hung tool call, a
wedged network connection, a model waiting on something that won't come),
and is stopped early rather than left to burn the rest of its time limit.
The idle limit must be well above the longest a single tool call can
legitimately run without output (Claude Code's Bash tool caps a call at
10 minutes).
"""
from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

# Why a session was stopped; also the result recorded for it.
TIMEOUT = "timeout"
IDLE = "idle"


def wait(proc: subprocess.Popen, transcript: Path, *, timeout_s: float, idle_s: float,
         stop: Callable[[], None], poll_s: float = 15.0) -> int | str:
    """Wait for proc to exit. Returns its exit status, or TIMEOUT / IDLE if
    it was stopped (with stop(), then waited for) because it ran timeout_s
    in all, or its transcript didn't grow for idle_s. idle_s 0: no idle check.
    """
    start = last_growth = time.monotonic()
    size = _size(transcript)
    while True:
        now = time.monotonic()
        left = timeout_s - (now - start)
        if left <= 0:
            why = TIMEOUT
            break
        try:
            return proc.wait(timeout=min(poll_s, left))
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        new_size = _size(transcript)
        if new_size != size:
            size, last_growth = new_size, now
        elif idle_s and now - last_growth >= idle_s:
            why = IDLE
            break
    log.warning("stopping session (%s): %s", why,
                "hit its time limit" if why == TIMEOUT
                else f"no transcript output for {int(now - last_growth)}s")
    stop()
    proc.wait()
    return why


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0
