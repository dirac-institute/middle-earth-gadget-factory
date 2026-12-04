"""Tell the maintainer things over Slack (an incoming webhook).

Used by the controller for run summaries and for problems a person has to
fix (expired login, missing secret, a sandbox that won't boot). If Slack
isn't set up, or the post fails, the message still goes to the log.
"""
from __future__ import annotations

import json
import logging
import urllib.request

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


def needs_human(secrets: Secrets | None, what: str, fix: str) -> None:
    """A problem only a person can fix. `fix` says what to do."""
    post(secrets, f":warning: *Gadget factory needs you*: {what}\n*To fix:* {fix}")
