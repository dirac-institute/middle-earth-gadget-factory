"""The Slack daemon: the maintainer commands the factory from Slack.

Factory issue #5. The "Gadget factory" Slack app connects in Socket Mode
(an outgoing websocket, so nothing listens on the host), using the
`slack-bot-token` and `slack-app-token` secrets and the `slack_bolt`
package. It runs as threads inside the scheduler process and only answers:
it never starts a run itself. A command that needs a run puts a Request
in the inbox, and the scheduler's main loop takes it from there and runs
it under the run lock like any scheduled run (scheduler.serve_requests).
So "one run at a time" stays in one place.

Commands, as an @mention in a channel, a direct message to the bot, or
`/factory <command>` if the app has that slash command:

    status        what's running, what's queued, the top of Ready, the last
                  run. No agent, no Claude usage.
    prioritize    queue a prioritizer pass (the same as a scheduled one)
    stop          the run going now stops after its current agent session,
                  and queued requests are dropped
    help          the list of commands

Only the Slack member IDs in `[slack] allowed_users` are obeyed (a command
can spend Claude usage); everyone else gets a polite refusal. An empty
list refuses everyone.

Talking to the prioritizer in a thread is the next step (factory issues
#5 and #6).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field

from . import board, cycle, notify, runstate
from .config import Config
from .secrets import Secrets

log = logging.getLogger(__name__)

BOT_TOKEN = "slack-bot-token"
APP_TOKEN = "slack-app-token"
DAEMON = "slack-daemon"       # notify.needs_human key
READY_SHOWN = 5               # cards of Ready shown by `status`

# The runs a Slack request can ask for: request kind -> (cycle.run kind, name).
REQUESTS = {"prioritize": ("prioritize", "prioritizer pass")}

HELP = ("Commands (mention me, DM me, or `/factory <command>`):\n"
        "• `status`: what's running, what's queued, the top of Ready, the last run\n"
        "• `prioritize`: queue a prioritizer pass\n"
        "• `stop`: stop the run going now after its current agent session, "
        "and drop queued requests\n"
        "• `help`: this list")


@dataclass
class Request:
    """A run asked for from Slack, waiting for the scheduler."""
    kind: str                # a key of REQUESTS
    user: str                # Slack member ID of who asked
    channel: str             # where to answer
    thread_ts: str = ""      # the thread to answer in ("" = the channel itself)
    asked: float = field(default_factory=time.time)

    @property
    def name(self) -> str:
        return REQUESTS[self.kind][1]


def _ago(t: float) -> str:
    minutes = int((time.time() - t) / 60)
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes / 60:.1f} h"


class Daemon:
    def __init__(self, cfg: Config, bot_token: str, app_token: str):
        self.cfg = cfg
        self._bot_token = bot_token
        self._app_token = app_token
        self._pending: list[Request] = []
        self._cond = threading.Condition()
        self.handler = None      # the slack_bolt Socket Mode handler, once connected

    # ── the inbox (handlers put, the scheduler takes) ────────────────────────

    def pending(self) -> list[Request]:
        with self._cond:
            return list(self._pending)

    def next_request(self) -> Request | None:
        with self._cond:
            return self._pending.pop(0) if self._pending else None

    def wait(self, seconds: float) -> None:
        """Sleep up to `seconds`, waking early if a request comes in."""
        with self._cond:
            if not self._pending:
                self._cond.wait(seconds)

    def _put(self, req: Request) -> None:
        with self._cond:
            self._pending.append(req)
            self._cond.notify_all()

    def _drop_all(self) -> list[Request]:
        with self._cond:
            dropped, self._pending = self._pending, []
            return dropped

    # ── commands ─────────────────────────────────────────────────────────────

    def handle(self, user: str, text: str, channel: str, thread_ts: str = "") -> str:
        """Act on one command; return the answer to post."""
        # A mention arrives as "<@U0BOT> status"; keep the words after it.
        words = re.sub(r"<@[A-Z0-9]+>", " ", text or "").strip().lower().split()
        command = words[0] if words else "help"
        if user not in self.cfg.slack_allowed_users:
            log.warning("slack: refused %r from %s (not in [slack] allowed_users)", command, user)
            return ("Sorry, I only take commands from the people listed in the factory's "
                    "`[slack] allowed_users` setting"
                    + (" (nobody yet)." if not self.cfg.slack_allowed_users else "."))
        log.info("slack: %s from %s", command, user)
        if command == "status":
            return self.status()
        if command == "stop":
            return self.stop(user)
        if command in REQUESTS:
            return self.queue(Request(command, user, channel, thread_ts))
        if command == "help":
            return HELP
        return f"I don't know `{command}`.\n{HELP}"

    def queue(self, req: Request) -> str:
        if any(p.kind == req.kind for p in self.pending()):
            return f"A {req.name} is already queued."
        busy = cycle.lock_held(self.cfg)
        self._put(req)
        if busy:
            return (f"Queued a {req.name}. It starts when the run going now finishes "
                    "(only one runs at a time); I'll say here when it starts.")
        return f"Queued a {req.name}: starting now. I'll say here when it's done."

    def stop(self, user: str) -> str:
        dropped = self._drop_all()
        dropped_text = (f" Dropped {len(dropped)} queued request(s): "
                        + ", ".join(r.name for r in dropped) + ".") if dropped else ""
        cur = runstate.current(self.cfg)
        if cur and cycle.lock_held(self.cfg):
            runstate.request_stop(self.cfg, f"<@{user}>")
            return (f"Stopping run {cur['run_id']} ({cur['kind']}): no new coding session "
                    "will start, and the closing prioritizer pass is skipped. An agent "
                    "session already going is let finish." + dropped_text)
        return "Nothing is running." + dropped_text

    def status(self) -> str:
        cfg = self.cfg
        lines = []
        cur, locked = runstate.current(cfg), cycle.lock_held(cfg)
        if cur and locked:
            lines.append(f"*Running:* {cur['kind']} run `{cur['run_id']}`, "
                         f"started {_ago(cur['started'])} ago.")
            s = cur.get("session")
            if s:
                what = s["agent"] + (f" on {s['item']}" if s.get("item") else "")
                lines.append(f"*Now:* {what}, for {_ago(s['started'])}.")
            stopper = runstate.stop_requested(cfg)
            if stopper:
                lines.append(f"*Stopping:* {stopper} asked it to stop.")
        elif locked:
            lines.append("*Running:* no run, but something holds the run lock "
                         "(a board sync, a `factoryctl check` or a login).")
        elif cur:
            lines.append(f"*Running:* nothing. (Run `{cur['run_id']}` didn't finish cleanly: "
                         "the controller stopped or crashed during it.)")
        else:
            lines.append("*Running:* nothing.")

        pending = self.pending()
        if pending:
            lines.append("*Queued:* " + ", ".join(
                f"{r.name} (asked by <@{r.user}> {_ago(r.asked)} ago)" for r in pending))

        ready = ready_cards(cfg)
        if ready:
            more = f", and {len(ready) - READY_SHOWN} more" if len(ready) > READY_SHOWN else ""
            lines.append(f"*Ready* (as the factory last left the board{more}):\n"
                         + "\n".join(f"{i}. {ref}" for i, ref in
                                     enumerate(ready[:READY_SHOWN], 1)))
        last = runstate.last(cfg)
        if last:
            lines.append(f"*Last run:* `{last['run_id']}`, ended {_ago(last['ended'])} ago: "
                         + last["outcome"].splitlines()[0])
        sched = cfg.schedule_times
        lines.append("*Schedule:* work sessions at " + (", ".join(sched["session"]) or "never")
                     + "; prioritizer passes at " + (", ".join(sched["prioritize"]) or "never")
                     + ".")
        return "\n".join(lines)

    # ── Slack ────────────────────────────────────────────────────────────────

    def reply(self, req: Request, text: str) -> None:
        notify.post_as_bot(self._bot_token, req.channel, text, req.thread_ts)

    def connect(self) -> None:
        """Connect to Slack in Socket Mode. Returns at once; slack_bolt's own
        threads receive the events (and reconnect if the connection drops)."""
        from slack_bolt import App
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        # App() checks the bot token with Slack (auth.test) straight away.
        app = App(token=self._bot_token)

        @app.event("app_mention")
        def on_mention(event, say):
            thread = event.get("thread_ts") or event.get("ts", "")
            say(text=self.handle(event.get("user", ""), event.get("text", ""),
                                 event.get("channel", ""), thread), thread_ts=thread)

        @app.event("message")
        def on_message(event, say):
            # Direct messages only. Channel messages that mention the bot
            # also arrive as app_mention, above; the rest aren't for us.
            # A subtype means an edit, a join, a bot's own post, ...
            if event.get("channel_type") != "im" or event.get("subtype") or event.get("bot_id"):
                return
            thread = event.get("thread_ts") or event.get("ts", "")
            say(text=self.handle(event.get("user", ""), event.get("text", ""),
                                 event.get("channel", ""), thread), thread_ts=thread)

        @app.event("reaction_added")
        def on_reaction(event):
            pass        # subscribed for later use; ignored for now

        @app.command("/factory")
        def on_command(ack, command, respond):
            ack()       # Slack wants this within 3 seconds
            respond(self.handle(command.get("user_id", ""), command.get("text", ""),
                                command.get("channel_id", "")))

        self.handler = SocketModeHandler(app, self._app_token)
        self.handler.connect()


def ready_cards(cfg: Config) -> list[str]:
    """The Ready column, top first, as the factory last saved the board
    (board-snapshot.json): no GitHub calls, so `status` answers at once."""
    snap = board._read(cfg.state() / board.SNAPSHOT) or {}
    cards = snap.get("cards", {})
    return [cards[i]["ref"] for i in snap.get("ready", []) if i in cards]


def start(cfg: Config) -> Daemon | None:
    """Start the daemon if the Slack app's tokens are there; None if not."""
    secrets = Secrets.load(cfg.secrets_dir)
    if not (secrets.has(BOT_TOKEN) and secrets.has(APP_TOKEN)):
        log.info("slack: no %s and %s secrets; Slack commands are off", BOT_TOKEN, APP_TOKEN)
        return None
    daemon = Daemon(cfg, secrets.get(BOT_TOKEN), secrets.get(APP_TOKEN))
    try:
        daemon.connect()
    except Exception as e:  # noqa: BLE001 -- the scheduler must keep going without Slack
        log.exception("slack: couldn't connect")
        notify.needs_human(secrets, f"the factory's Slack bot couldn't connect "
                           f"({type(e).__name__}: {e}); Slack commands are off",
                           f"check the `{BOT_TOKEN}` and `{APP_TOKEN}` secrets (SECRETS.md), "
                           "then `deploy/factory.sh restart`", key=DAEMON)
        return None
    notify.resolved(secrets, DAEMON, "The factory's Slack bot is connected again.")
    if cfg.slack_allowed_users:
        log.info("slack: connected; taking commands from %s", ", ".join(cfg.slack_allowed_users))
    else:
        log.warning("slack: connected, but [slack] allowed_users is empty: every command "
                    "will be refused")
    return daemon
