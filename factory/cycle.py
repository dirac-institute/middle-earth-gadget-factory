"""One factory run: checks, prioritization, then coding sessions.

    preflight     secrets present, GitHub token works, AI login works,
                  enough disk. Anything wrong goes to Slack and stops the run.
    prioritize    the prioritization agent writes the work queue; the
                  controller publishes it to the queue issue.
    code          for each queue entry, in order: one coding agent in a fresh
                  sandbox VM, until the run's session or time budget is used.
    summarize     a summary of the run goes to the log, the queue issue
                  and Slack.

Only one run happens at a time (a lock file), and within a run only one
agent runs at a time: everything here is sequential.
"""
from __future__ import annotations

import fcntl
import logging
import shutil
import time
from datetime import datetime
from pathlib import Path

from . import agents, notify, prompts, providers, workqueue
from .config import Config
from .github import GitHub, GitHubError, split_ref
from .sandbox import base_image
from .sandbox.vm import SandboxError
from .secrets import MissingSecret, Secrets

log = logging.getLogger(__name__)

MIN_FREE_GB = 15        # don't start without this much free disk under state_dir
KEEP_RUNS_DAYS = 60
# Coding session results after which the run stops: the problem is in the
# environment, so later sessions would fail the same way.
STOP_RESULTS = {"blocked"}


class RunAborted(Exception):
    pass


def run(cfg: Config, *, item: str | None = None, prioritize_only: bool = False) -> bool:
    """One run. With `item` (owner/repo#N), skip prioritization and code just that.

    Returns False if another run holds the lock.
    """
    lock = open(cfg.state() / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("another run is in progress; not starting")
        return False

    run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    run_dir = cfg.state("runs", run_id)
    handler = logging.FileHandler(run_dir / "run.log")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    secrets = None
    try:
        log.info("run %s starting", run_id)
        _prune_old_runs(cfg)
        secrets = Secrets.load(cfg.secrets_dir)
        ctx = agents.RunContext(cfg=cfg, secrets=secrets, provider=providers.get(cfg),
                                run_dir=run_dir,
                                deadline=time.monotonic() + cfg.run_limit_minutes * 60)
        gh = preflight(ctx)
        if item:
            entries = [workqueue.Entry(1, *split_ref(item), "requested by hand")]
        else:
            entries = prioritize(ctx, gh)
        results = [] if prioritize_only else code(ctx, gh, entries)
        summarize(ctx, gh, run_id, entries, results)
    except RunAborted as e:
        log.error("run aborted: %s", e)
    except Exception as e:  # noqa: BLE001 -- report anything unexpected, then stop
        log.exception("run failed")
        notify.needs_human(secrets, f"run {run_id} crashed: {type(e).__name__}: {e}",
                           f"see {run_dir}/run.log in the controller's state directory")
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()
        lock.close()
    return True


def _prune_old_runs(cfg: Config) -> None:
    cutoff = time.time() - KEEP_RUNS_DAYS * 86400
    for d in cfg.state("runs").iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


# ── preflight ─────────────────────────────────────────────────────────────────

def preflight(ctx: agents.RunContext) -> GitHub:
    """Check everything a person might need to fix. Returns a GitHub client."""
    cfg, secrets, provider = ctx.cfg, ctx.secrets, ctx.provider

    def abort(what: str, fix: str):
        notify.needs_human(secrets, what, fix)
        raise RunAborted(what)

    try:
        gh = GitHub(secrets.get("github-token"))
        for name in provider.credential_secrets(secrets).values():
            secrets.get(name)
    except MissingSecret as e:
        abort(str(e), f"add it to the secrets directory as SECRETS.md describes")

    try:
        log.info("GitHub token belongs to %s", gh.whoami())
    except GitHubError as e:
        abort(f"the GitHub token doesn't work ({e})",
              "make a new fine-grained token (SECRETS.md) and write it to `github-token`")

    for warning in provider.credential_problems(secrets):
        notify.needs_human(secrets, warning, provider.refresh_instructions())

    free = base_image.free_gb(cfg.state_dir)
    if free < MIN_FREE_GB:
        abort(f"only {free:.1f} GB free under the state directory (need {MIN_FREE_GB})",
              "free some disk on the host")

    check = agents.health_check(ctx)
    if not check.ok:
        if check.auth_failed:
            abort("the AI agent login was rejected", provider.refresh_instructions())
        abort(f"the AI agent health check failed: {check.detail}",
              f"see {ctx.run_dir}/health-check.jsonl")
    log.info("preflight ok")
    return gh


# ── prioritize ────────────────────────────────────────────────────────────────

def _previous_queue(cfg: Config) -> str:
    try:
        return (cfg.state() / "queue.md").read_text()
    except OSError:
        return "(none yet)"


def prioritize(ctx: agents.RunContext, gh: GitHub) -> list[workqueue.Entry]:
    cfg = ctx.cfg
    rows = "\n".join(f"| {r.github} | {'yes' if r.sandbox else 'no'} |" for r in cfg.repos)
    clone = [{"repo": r.github, "dest": f"/work/repos/{r.name}"} for r in cfg.repos]
    if cfg.factory_repo:
        clone.append({"repo": cfg.factory_repo, "dest": "/work/gadget-factory"})
    prompt = prompts.render(
        cfg, "prioritizer",
        REPOS_TABLE=rows,
        FACTORY_REPO=cfg.factory_repo or "(not on GitHub yet)",
        QUEUE_ISSUE=cfg.queue_issue or "(none set up yet)",
        PREVIOUS_QUEUE=_previous_queue(cfg),
        OUTPUT_FILE="/run/factory/out/queue.md",
        MAX_SESSIONS=str(cfg.max_coding_sessions),
        MAX_ITEMS=str(max(5, cfg.max_coding_sessions * 2)),
    )
    outcome = agents.run_in_container(ctx, agents.AGENT_TYPES["prioritizer"], label="prioritizer",
                                      prompt=prompt, workdir="/work", clone=clone)
    _check_session(ctx, outcome, "prioritization agent")

    queue_file = ctx.run_dir / "prioritizer" / "out" / "queue.md"
    if not queue_file.exists():
        raise RunAborted("the prioritization agent wrote no queue")
    text = queue_file.read_text()
    shutil.copyfile(queue_file, cfg.state() / "queue.md")
    entries = workqueue.parse(text)
    log.info("queue: %s", ", ".join(e.ref for e in entries) or "(empty)")

    if cfg.queue_issue:
        repo, num = split_ref(cfg.queue_issue)
        try:
            gh.set_issue_body(repo, num, text)
        except GitHubError as e:
            log.error("couldn't publish the queue: %s", e)
    return entries


def _check_session(ctx: agents.RunContext, outcome: agents.Outcome, who: str) -> None:
    s = outcome.session
    if s.auth_failed:
        notify.needs_human(ctx.secrets, f"the {who} was refused by the AI service (login)",
                           ctx.provider.refresh_instructions())
        raise RunAborted(f"{who}: login refused")
    log.info("%s finished: ok=%s result=%s %s", who, s.ok, outcome.result or "(none)", s.detail)
    if s.text:
        log.info("%s summary:\n%s", who, s.text)


# ── code ─────────────────────────────────────────────────────────────────────

def code(ctx: agents.RunContext, gh: GitHub, entries: list[workqueue.Entry]) -> list[tuple]:
    """Coding sessions down the queue. Returns [(entry, result string)]."""
    cfg = ctx.cfg
    results = []
    for entry in entries:
        if len(results) >= cfg.max_coding_sessions:
            log.info("session limit (%d) reached", cfg.max_coding_sessions)
            break
        if ctx.minutes_left() < cfg.min_minutes_for_session:
            log.info("under %d minutes left; no more sessions", cfg.min_minutes_for_session)
            break
        repo = cfg.repo(entry.repo)
        if repo is None or not repo.sandbox:
            log.info("skipping %s: repo not set up for sandboxes", entry.ref)
            continue
        try:
            item = gh.item(entry.repo, entry.number)
        except GitHubError as e:
            log.error("skipping %s: %s", entry.ref, e)
            continue
        if item.get("state") != "open":
            log.info("skipping %s: it's %s", entry.ref, item.get("state"))
            continue

        n = len(results) + 1
        kind = "pull request" if "pull_request" in item else "issue"
        prompt = prompts.render(
            cfg, "coder", REPO=repo.github, REPO_NAME=repo.name, FQDN=repo.fqdn,
            ITEM_REF=entry.ref, ITEM_NUMBER=str(entry.number), ITEM_KIND=kind,
            ITEM_TITLE=item.get("title", ""), ITEM_URL=item.get("html_url", ""),
            ITEM_NOTE=entry.note or "(no reason given)")
        log.info("coding session %d: %s (%s)", n, entry.ref, kind)
        try:
            outcome = agents.run_in_sandbox(ctx, agents.AGENT_TYPES["coder"],
                                            label=f"coder-{n}", prompt=prompt, repo=repo)
        except SandboxError as e:
            notify.needs_human(ctx.secrets, f"a sandbox VM failed for {entry.ref}: {e}",
                               f"see {ctx.run_dir}/run.log; try `factoryctl sandbox --repo {repo.name}`")
            results.append((entry, "sandbox-failed"))
            break
        _check_session(ctx, outcome, f"coding agent ({entry.ref})")
        result = "timeout" if outcome.timed_out else (outcome.result or "no-result")
        results.append((entry, result))
        if result in STOP_RESULTS:
            log.info("stopping: session ended %s", result)
            break
    return results


# ── summarize ────────────────────────────────────────────────────────────────

def summarize(ctx: agents.RunContext, gh: GitHub, run_id: str,
              entries: list[workqueue.Entry], results: list[tuple]) -> None:
    lines = [f"Factory run {run_id}: {len(entries)} queued, {len(results)} coding session(s)."]
    for entry, result in results:
        lines.append(f"- {entry.ref}: {result}")
    text = "\n".join(lines)
    log.info("%s", text)
    if ctx.cfg.queue_issue:
        repo, num = split_ref(ctx.cfg.queue_issue)
        try:
            gh.comment(repo, num, "🤖 **Factory controller**\n\n" + text)
        except GitHubError as e:
            log.error("couldn't post the run summary: %s", e)
    if ctx.cfg.post_run_summary:
        notify.post(ctx.secrets, text)


def last_run_dir(cfg: Config) -> Path | None:
    runs = sorted(cfg.state("runs").iterdir())
    return runs[-1] if runs else None
