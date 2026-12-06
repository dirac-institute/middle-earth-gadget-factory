"""Plan usage: read around every agent session, and checked before each.

Ported from gadget-monitor's nightly/usage.py (factory issue #4). The
numbers are the ones /usage shows in Claude Code: percent used of the
plan's rolling 5-hour window and of its week, for the whole account, so
the maintainer's own use counts too.

- **Metering.** Before and after each agent session the controller reads
  the usage, and appends a line per session to plan-usage.jsonl in the
  state directory: its kind, label, item, both readings, and the
  percentage points of the 5-hour window and the week it used.
- **The gate.** A session starts only if the plan has room for it: the
  current usage, plus the most a recent session of the same kind used
  (plus the closing prioritizer pass, for a coding session in a work
  session), plus a buffer, must stay within 100% for both the window and
  the week. The week's buffer is the larger one, because running out of
  the week locks the maintainer out for days. Buffers and the on/off
  switch are `[usage]` in config/factory.toml.
- **The summary.** The run's usage, start to end and per session, goes in
  the run summary posted to Slack. `factoryctl usage` shows the usage now
  and the recent sessions' (report()).

The endpoint isn't a documented API. With no reading the gate stays shut
(better a session lost than the maintainer locked out of the plan) and
Slack says so; `[usage] gate = false` opens it if the endpoint breaks.
"""
from __future__ import annotations

import json
import logging
import statistics
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import notify
from .config import Config
from .providers import Provider
from .secrets import Secrets

log = logging.getLogger(__name__)

RECORD = "plan-usage.jsonl"
# Size a session from this many recent ones of its kind, so the estimate
# follows changes in the prompts or the work.
HISTORY = 14
# Until a kind has a recorded session: what one is assumed to use, in
# percentage points of the 5-hour window and of the week. Guesses.
DEFAULT_NEED = {"coder": (15.0, 3.0), "prioritizer": (5.0, 1.0)}
NOTIFY_KEY = "plan-usage"


@dataclass
class Reading:
    at: str
    five_hour: float | None = None
    seven_day: float | None = None
    five_hour_resets_at: str | None = None
    seven_day_resets_at: str | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.five_hour is not None and self.seven_day is not None

    def describe(self) -> str:
        if not self.ok:
            return f"unavailable ({self.error or 'no numbers'})"
        return f"5-hour window {self.five_hour:g}%, week {self.seven_day:g}%"


@dataclass
class Check:
    ok: bool
    why: str
    reading: Reading | None      # None if the provider can't report usage


def _window(reading: dict, key: str):
    """Which window a reading's number belongs to: its reset time, to the
    minute (it varies by a fraction of a second from call to call)."""
    t = reading.get(key + "_resets_at")
    if not t:
        return None
    try:
        return round(datetime.fromisoformat(t).timestamp() / 60)
    except ValueError:
        return t


def used(readings: list[dict], key: str = "five_hour") -> float:
    """Percentage points of a window (key "five_hour" or "seven_day") used
    across readings, oldest first.

    The window can reset in between, so add up the use within each window,
    keyed by its reset time. The window open at the first reading counts
    from that reading; one opened later (or one not open at all: 0%, no
    reset time) counts from 0.
    """
    readings = [r for r in readings if r.get(key) is not None]
    if not readings:
        return 0.0
    by_window: dict = {}
    for r in readings:
        by_window.setdefault(_window(r, key), []).append(r[key])
    first = _window(readings[0], key)
    return float(sum(max(vals) - (vals[0] if w == first else 0)
                     for w, vals in by_window.items() if w is not None))


def load(state_dir: Path) -> list[dict]:
    """Every session recorded in plan-usage.jsonl, oldest first."""
    out = []
    try:
        lines = (state_dir / RECORD).read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def need(history: list[dict], kind: str) -> tuple[float, float, int]:
    """What a session of this kind needs, in percentage points of the window
    and the week: the most any of the last HISTORY recorded ones used.
    Also returns how many sessions that's from (0: DEFAULT_NEED)."""
    past = [r for r in history if r.get("kind") == kind and "five_hour_used" in r][-HISTORY:]
    if not past:
        five, week = DEFAULT_NEED.get(kind, DEFAULT_NEED["coder"])
        return five, week, 0
    return (max(r["five_hour_used"] for r in past),
            max(r["week_used"] for r in past), len(past))


class Meter:
    """Plan usage for one run: reads it, gates sessions on it, records it."""

    def __init__(self, cfg: Config, provider: Provider, secrets: Secrets, run_id: str):
        self.cfg, self.provider, self.secrets, self.run_id = cfg, provider, secrets, run_id
        self.readings: list[Reading] = []     # this run's, oldest first
        self.sessions: list[dict] = []        # this run's records
        self.stopped = ""                     # why the gate held a session back

    def read(self) -> Reading | None:
        """The usage now, or None if the provider can't report it."""
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            numbers = self.provider.plan_usage(self.secrets)
        except Exception as e:  # noqa: BLE001 -- anything here just means "no reading"
            reading = Reading(at, error=f"{type(e).__name__}: {e}")
        else:
            if numbers is None:
                return None
            reading = Reading(at, **{k: numbers.get(k) for k in (
                "five_hour", "seven_day", "five_hour_resets_at", "seven_day_resets_at")})
        log.info("plan usage: %s", reading.describe())
        self.readings.append(reading)
        return reading

    def check(self, kinds: list[str]) -> Check:
        """Is there room for a session of kinds[0] (and then the rest)?

        Reads the usage now; the reading is the session's "before" one.
        """
        reading = self.read()
        if reading is None:
            return Check(True, "the agent runtime doesn't report plan usage", None)
        if not reading.ok:
            why = f"no plan-usage reading ({reading.error})"
            if not self.cfg.usage_gate:
                return Check(True, why + "; the gate is off", reading)
            notify.needs_human(
                self.secrets, f"the factory couldn't read the Claude plan usage, so it isn't "
                f"starting agent sessions: {reading.error}",
                "if it persists, the usage endpoint may have changed: set `[usage] gate = "
                "false` in config/factory.toml to run without the gate (and see "
                "factory/usage.py)", key=NOTIFY_KEY)
            self.stopped = why
            return Check(False, why, reading)
        notify.resolved(self.secrets, NOTIFY_KEY, "The factory can read the Claude plan usage again.")

        history = load(self.cfg.state_dir)
        five_need = week_need = 0.0
        parts = []
        for kind in kinds:
            f, w, n = need(history, kind)
            five_need += f
            week_need += w
            parts.append(f"{kind} {f:g}/{w:g} ({f'max of last {n}' if n else 'default'})")
        five_buf, week_buf = self.cfg.usage_five_hour_buffer, self.cfg.usage_week_buffer
        ok = (reading.five_hour + five_need + five_buf <= 100
              and reading.seven_day + week_need + week_buf <= 100)
        why = (f"5-hour window {reading.five_hour:g}% + {five_need:g} + {five_buf:g} buffer, "
               f"week {reading.seven_day:g}% + {week_need:g} + {week_buf:g} buffer "
               f"(needs, window/week: {', '.join(parts)})")
        log.info("plan usage %s: %s", "has room" if ok else "has NO room", why)
        if not ok and not self.cfg.usage_gate:
            return Check(True, why + "; the gate is off", reading)
        if not ok:
            self.stopped = f"no room in the plan for a {kinds[0]} session: {why}"
        return Check(ok, why, reading)

    def record(self, kind: str, label: str, before: Reading | None, item: str = "") -> dict | None:
        """After a session: read the usage again, and record the session.
        Returns the record (None if there's no usage to record)."""
        if before is None:
            return None
        after = self.read()
        if after is None:
            return None
        rec = {"run": self.run_id, "label": label, "kind": kind, "item": item,
               "before": asdict(before), "after": asdict(after)}
        if before.ok and after.ok:
            pair = [asdict(before), asdict(after)]
            rec["five_hour_used"] = used(pair, "five_hour")
            rec["week_used"] = used(pair, "seven_day")
        self.sessions.append(rec)
        try:
            with open(self.cfg.state() / RECORD, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            log.error("couldn't record plan usage: %s", e)
        return rec

    def run_used(self) -> tuple[float, float] | None:
        """Percentage points of the 5-hour window and of the week used from
        the run's first good reading to its last; None without one."""
        pair = [asdict(r) for r in self.readings if r.ok]
        if not pair:
            return None
        return used(pair, "five_hour"), used(pair, "seven_day")

    def summary(self) -> str:
        """The run's usage in a few lines, for the run summary ("" if none)."""
        if not self.readings:
            return ""
        good = [r for r in self.readings if r.ok]
        if not good:
            lines = [f"Plan usage: {self.readings[-1].describe()}."]
        else:
            first, last = good[0], good[-1]
            five, week = self.run_used()
            lines = [f"Plan usage: 5-hour window {first.five_hour:g}% → {last.five_hour:g}% "
                     f"(+{five:g}), week {first.seven_day:g}% → {last.seven_day:g}% (+{week:g})."]
            per = [f"{r['label']}{' ' + r['item'] if r['item'] else ''} "
                   f"+{r['five_hour_used']:g}" if "five_hour_used" in r
                   else f"{r['label']} ?" for r in self.sessions]
            if per:
                lines.append("5-hour window used per session: " + ", ".join(per) + ".")
        if self.stopped:
            lines.append(f"Sessions held back: {self.stopped}.")
        return "\n".join(lines)


def report(cfg: Config, provider: Provider, secrets: Secrets, n: int = 14) -> str:
    """The usage now and the last n sessions' usage, for `factoryctl usage`."""
    lines = []
    meter = Meter(cfg, provider, secrets, "report")
    now = meter.read()
    lines.append("now: " + (now.describe() if now else "the agent runtime doesn't report it"))
    history = load(cfg.state_dir)
    recent = history[-n:]
    if not recent:
        lines.append(f"no sessions recorded yet ({cfg.state_dir / RECORD})")
        return "\n".join(lines)
    lines.append(f"\n{'run':<26} {'session':<22} {'start%':>6} {'window':>6} {'week':>5}  item")
    for r in recent:
        before = r.get("before") or {}
        if "five_hour_used" in r:
            nums = f"{before.get('five_hour', 0):>6g} {r['five_hour_used']:>+6g} {r['week_used']:>+5g}"
        else:
            nums = f"{'(no reading)':>19}"
        lines.append(f"{r.get('run', '?'):<26} {r.get('label', '?'):<22} {nums}  {r.get('item', '')}")
    lines.append("")
    for kind in sorted({r.get("kind", "?") for r in history}):
        got = [r["five_hour_used"] for r in history if r.get("kind") == kind
               and "five_hour_used" in r][-HISTORY:]
        if got:
            lines.append(f"{kind}: 5-hour window per session, last {len(got)}: median "
                         f"{statistics.median(got):g}, max {max(got):g} percentage points")
    return "\n".join(lines)
