"""What each run used, against the sizes the prioritizer gave the work.

Factory issue #34. The prioritizer sizes each item (the board's Size
field); coding sessions then take what they take. This module adds that
up, so the two can be compared:

- **The ledger.** For every agent session of a run (prioritizer passes and
  coding sessions): the item, its size on the board when the session
  started, the result, wall-clock minutes, turns, cost (the list-price
  equivalent Claude Code reports, whatever the plan), and (issue #44)
  minutes spent waiting on the model, tokens (by kind and by model), and
  the size of the context (at the start, at its peak, against the model's
  limit, and how often it was compacted), and the percentage
  points of the plan's 5-hour window and week it used (usage.py's
  reading). At the end of the run, one line for the whole run, with its
  totals, is appended to usage.jsonl in the state directory, kept
  indefinitely (a few hundred bytes a run).
- **The run summary.** totals_line(): the run's totals, posted to Slack
  with the rest of the summary.
- **The prioritizer's feedback.** actuals_table(): per size, the median
  and range of minutes, cost and window used by recent coding sessions,
  shown in the prioritizer's prompt so it can calibrate its sizes.
- **Where the tokens go.** kinds_table(): per kind of session (each
  prioritizer pass, and coding sessions), what recent ones took in time,
  tokens and context; and their tokens by model. `factoryctl usage`
  prints it (issue #44: is the prioritizer worth making cheaper?).

usage.py's plan-usage.jsonl stays the gate's record (a line per session);
this one is the accounting (a line per run).
"""
from __future__ import annotations

import json
import logging
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

RECORD = "usage.jsonl"
# The prioritizer's table is built from this many recent sized coding sessions.
CALIBRATION_SESSIONS = 30
# Sizes in the order the table lists them; others follow, alphabetically.
SIZE_ORDER = ["XS", "S", "M", "L", "XL"]


class Ledger:
    """The agent sessions of one run, and the run's line in usage.jsonl."""

    def __init__(self, run_id: str, kind: str, time_limit_minutes: int):
        self.run_id, self.kind, self.time_limit_minutes = run_id, kind, time_limit_minutes
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._t0 = time.monotonic()
        self.sessions: list[dict] = []

    def add(self, *, kind: str, label: str, minutes: float, result: str = "",
            item: str = "", size: str = "", session=None, plan: dict | None = None) -> dict:
        """Record one agent session. session is its SessionResult (None if it
        never produced one: say, the sandbox VM failed); plan is its
        plan-usage record from usage.Meter.record() (None without one)."""
        context = getattr(session, "context", None) or {}
        rec = {"kind": kind, "label": label, "item": item, "size": size, "result": result,
               "minutes": round(minutes, 1),
               "api_minutes": getattr(session, "api_minutes", None),
               "turns": getattr(session, "turns", None),
               "cost_usd": getattr(session, "cost_usd", None),
               "tokens": getattr(session, "tokens", None),
               "models": getattr(session, "models", None),
               "context_first": context.get("first"),
               "context_peak": context.get("peak"),
               "context_window": context.get("window"),
               "compactions": context.get("compactions"),
               "five_hour_used": (plan or {}).get("five_hour_used"),
               "week_used": (plan or {}).get("week_used")}
        self.sessions.append(rec)
        return rec

    def minutes(self) -> float:
        return (time.monotonic() - self._t0) / 60

    def totals(self, plan_used: tuple[float, float] | None) -> dict:
        """The run's totals. plan_used: (window, week) points from
        usage.Meter.run_used(), which includes use between sessions (the
        maintainer's own, say), so it can exceed the sessions' sum."""
        def total(key):
            vals = [s[key] for s in self.sessions if s.get(key) is not None]
            return round(sum(vals), 4) if vals else None
        tokens = None
        for s in self.sessions:
            for k, v in (s.get("tokens") or {}).items():
                tokens = tokens or {}
                tokens[k] = tokens.get(k, 0) + v
        return {"sessions": len(self.sessions),
                "coding_sessions": sum(1 for s in self.sessions if s["kind"] == "coder"),
                "minutes": round(self.minutes(), 1),
                "time_limit_minutes": self.time_limit_minutes,
                "session_minutes": total("minutes"),
                "api_minutes": total("api_minutes"),
                "turns": total("turns"),
                "cost_usd": total("cost_usd"),
                "tokens": tokens,
                "five_hour_used": plan_used[0] if plan_used else None,
                "week_used": plan_used[1] if plan_used else None}

    def totals_line(self, plan_used: tuple[float, float] | None) -> str:
        """The run's totals in one line, for the run summary."""
        t = self.totals(plan_used)
        parts = [f"{t['sessions']} agent session(s) ({t['coding_sessions']} coding)",
                 f"{t['minutes']:g} of {t['time_limit_minutes']} minutes"]
        if t["turns"] is not None:
            parts.append(f"{t['turns']:g} turns")
        if t["tokens"]:
            parts.append(tokens_text(t["tokens"]))
        if t["cost_usd"] is not None:
            parts.append(f"${t['cost_usd']:.2f} at list price")
        if plan_used:
            parts.append(f"5-hour window +{plan_used[0]:g}, week +{plan_used[1]:g}")
        return "Run totals: " + ", ".join(parts) + "."

    def write(self, state_dir: Path, plan_used: tuple[float, float] | None, ended: str) -> None:
        """Append the run's line to usage.jsonl. ended: "ok", "aborted" or "crashed"."""
        rec = {"run": self.run_id, "kind": self.kind, "started": self.started_at,
               "ended": ended, "totals": self.totals(plan_used), "sessions": self.sessions}
        try:
            with open(state_dir / RECORD, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            log.error("couldn't record the run's usage: %s", e)


def _k(n: float) -> str:
    """A token count, short: 950, 12k, 1.2M."""
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return f"{n:.0f}"


def tokens_text(tokens: dict) -> str:
    """'1.2M tokens (1.1M cache reads, 8k output)'."""
    total = sum(tokens.values())
    return (f"{_k(total)} tokens ({_k(tokens.get('cache_read', 0))} cache reads, "
            f"{_k(tokens.get('output', 0))} output)")


def context_text(rec: dict) -> str:
    """'context 30k at the start, 140k at most of 200k, compacted once'."""
    text = f"context {_k(rec['context_first'] or 0)} at the start, {_k(rec['context_peak'])} at most"
    if rec.get("context_window"):
        text += f" of {_k(rec['context_window'])}"
    n = rec.get("compactions") or 0
    if n:
        text += ", compacted once" if n == 1 else f", compacted {n} times"
    return text


def session_note(rec: dict) -> str:
    """What a session took, for the controller's comment on its item."""
    parts = [f"{rec['minutes']:g} min"]
    if rec["turns"] is not None:
        parts.append(f"{rec['turns']} turns")
    if rec.get("tokens"):
        parts.append(tokens_text(rec["tokens"]))
    if rec.get("context_peak") is not None:
        parts.append(context_text(rec))
    if rec["cost_usd"] is not None:
        parts.append(f"${rec['cost_usd']:.2f} at list price")
    if rec["five_hour_used"] is not None:
        parts.append(f"+{rec['five_hour_used']:g} points of the 5-hour window")
    return ", ".join(parts)


def load(state_dir: Path) -> list[dict]:
    """Every run recorded in usage.jsonl, oldest first (bad lines skipped)."""
    try:
        lines = (state_dir / RECORD).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("sessions"), list):
            out.append(rec)
    return out


def _spread(values: list[float], fmt: str, show=None) -> str:
    """'median (min–max)'; show, if given, formats each number instead of fmt."""
    if not values:
        return "–"
    show = show or fmt.format
    med, low, high = (show(v) for v in (statistics.median(values), min(values), max(values)))
    return med if low == high else f"{med} ({low}–{high})"


def actuals_table(runs: list[dict], n: int = CALIBRATION_SESSIONS) -> str:
    """A markdown table: per size, what the last n sized coding sessions took."""
    sessions = [s for r in runs for s in r["sessions"]
                if isinstance(s, dict) and s.get("kind") == "coder" and s.get("size")][-n:]
    if not sessions:
        return "(no sized coding sessions recorded yet)"
    by_size: dict[str, list[dict]] = {}
    for s in sessions:
        by_size.setdefault(str(s["size"]), []).append(s)
    order = sorted(by_size, key=lambda z: (SIZE_ORDER.index(z.upper())
                                           if z.upper() in SIZE_ORDER else len(SIZE_ORDER), z))
    lines = ["| Size | Sessions | Minutes | Cost, USD | 5-hour window, points | Results |",
             "|---|---|---|---|---|---|"]
    for size in order:
        got = by_size[size]

        def vals(key):
            return [s[key] for s in got if isinstance(s.get(key), (int, float))]
        results: dict[str, int] = {}
        for s in got:
            results[s.get("result") or "?"] = results.get(s.get("result") or "?", 0) + 1
        lines.append(f"| {size} | {len(got)} | {_spread(vals('minutes'), '{:.0f}')} | "
                     f"{_spread(vals('cost_usd'), '{:.2f}')} | "
                     f"{_spread(vals('five_hour_used'), '{:g}')} | "
                     + ", ".join(f"{k} {v}" for k, v in sorted(results.items())) + " |")
    lines.append("")
    lines.append(f"(Last {len(sessions)} coding sessions with a size; median, then range.)")
    return "\n".join(lines)


def _group(s: dict) -> str:
    # Prioritizer passes by name (the opening and closing passes differ);
    # coding sessions together.
    if s.get("kind") == "prioritizer":
        return str(s.get("label") or "prioritizer")
    return str(s.get("kind") or "?")


def kinds_table(runs: list[dict], n: int = CALIBRATION_SESSIONS) -> str:
    """A markdown table: what the last n sessions of each kind took, in time,
    tokens and context (factory issue #44), then their tokens by model."""
    groups: dict[str, list[dict]] = {}
    for s in (s for r in runs for s in r["sessions"] if isinstance(s, dict)):
        groups.setdefault(_group(s), []).append(s)
    if not groups:
        return "(no sessions recorded yet)"
    lines = ["| Sessions of | n | Minutes | API minutes | Tokens | Cache reads | Output |"
             " Context at start | Peak context | Compactions | Cost, USD |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    models: dict[str, dict] = {}
    for name in sorted(groups):
        got = groups[name][-n:]

        def vals(key, got=got):
            return [s[key] for s in got if isinstance(s.get(key), (int, float))]

        def token_vals(key, got=got):
            return [s["tokens"].get(key, 0) for s in got if isinstance(s.get("tokens"), dict)]
        totals = [sum(s["tokens"].values()) for s in got if isinstance(s.get("tokens"), dict)]
        lines.append(" | ".join([
            f"| {name}", str(len(got)), _spread(vals("minutes"), "{:.0f}"),
            _spread(vals("api_minutes"), "{:.0f}"),
            _spread(totals, "{}", _k), _spread(token_vals("cache_read"), "{}", _k),
            _spread(token_vals("output"), "{}", _k),
            _spread(vals("context_first"), "{}", _k), _spread(vals("context_peak"), "{}", _k),
            _spread(vals("compactions"), "{:.0f}"), _spread(vals("cost_usd"), "{:.2f}")]) + " |")
        for s in got:
            for model, use in (s.get("models") or {}).items():
                m = models.setdefault(model, {})
                for k, v in use.items():
                    if isinstance(v, (int, float)):
                        m[k] = m.get(k, 0) + v
    lines.append("")
    lines.append(f"(Last {n} sessions of each; median, then range.)")
    if models:
        lines += ["", "| Model | Input | Cache reads | Cache writes | Output | Cost, USD |",
                  "|---|---|---|---|---|---|"]
        for model, m in sorted(models.items()):
            lines.append(f"| {model} | {_k(m.get('input', 0))} | {_k(m.get('cache_read', 0))} | "
                         f"{_k(m.get('cache_write', 0))} | {_k(m.get('output', 0))} | "
                         f"{m.get('cost_usd', 0):.2f} |")
        lines.append("")
        lines.append("(The same sessions, summed by model.)")
    return "\n".join(lines)
