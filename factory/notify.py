"""Tell the maintainer things over Slack (an incoming webhook).

Used by the controller for run summaries and for problems a person has to
fix (expired login, missing secret, a sandbox that won't boot). If Slack
isn't set up, or the post fails, the message still goes to the log.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from pathlib import Path

from .secrets import Secrets

log = logging.getLogger(__name__)


def post(secrets: Secrets | None, text: str) -> bool:
    log.info("notify: %s", text)
    if secrets is None or not secrets.has("slack-webhook-url"):
        log.warning("notify: no slack-webhook-url secret; message only logged")
        return False
    req = urllib.request.Request(
        secrets.get("slack-webhook-url"),
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20):
            return True
    except Exception as e:  # noqa: BLE001 -- a failed notification must never stop a run
        log.error("notify: Slack post failed: %s", e)
        return False


# Where needs_human() remembers what it has already said (set by configure()).
_seen_file: Path | None = None
REMIND_HOURS = 24


def configure(state_dir: Path) -> None:
    global _seen_file
    _seen_file = state_dir / "notified.json"


def _load_seen() -> dict:
    try:
        return json.loads(_seen_file.read_text())
    except (AttributeError, OSError, ValueError):
        return {}


def needs_human(secrets: Secrets | None, what: str, fix: str, key: str | None = None) -> None:
    """A problem only a person can fix. `fix` says what to do.

    With a `key` (e.g. "claude-login"), the same problem is posted once and
    then at most every REMIND_HOURS until resolved(key) is called, so a
    problem that persists across checks doesn't flood Slack.
    """
    if key and _seen_file:
        seen = _load_seen()
        if time.time() - seen.get(key, 0) < REMIND_HOURS * 3600:
            log.info("notify: %s (already reported; not posting again yet)", what)
            return
        seen[key] = time.time()
        _seen_file.write_text(json.dumps(seen))
    post(secrets, f":warning: *Gadget factory needs you*: {what}\n*To fix:* {fix}")


def resolved(secrets: Secrets | None, key: str, text: str) -> None:
    """A problem reported under `key` is fixed: say so, once."""
    seen = _load_seen()
    if key in seen and _seen_file:
        del seen[key]
        _seen_file.write_text(json.dumps(seen))
        post(secrets, f":white_check_mark: {text}")
