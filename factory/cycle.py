"""Factory runs.

A run is one of these kinds (each started by the scheduler, or by hand with
`factoryctl run-now`):

    session       a work session: prioritize, then coding sessions down the
                  queue, then prioritize again, so the queue the maintainer
                  sees during the day reflects the night's work
    prioritize    the prioritization agent only
    login-check   preflight only, posting to Slack only if something needs
                  fixing (so a dead login is found during the day, not at 1 AM)

and, by hand only, a coding session on one named item (`--item`).

Separately, every [schedule] board_sync_minutes, board_sync() adds new open
issues and PRs to the kanban board (board.py). It is not a run: no agent,
no preflight, no run directory; it is skipped while a run holds the lock.

Every run starts with the preflight: secrets present, GitHub token works,
AI login works, enough disk. Anything wrong goes to Slack (once, then a
daily reminder) and stops the run. It also checks that each repo's default
branch is protected by a ruleset (for repos coding agents work on); a repo
that isn't is reported the same way, and coding agents skip it, but the
run goes on.

Only one run happens at a time (a lock file), and within a run only one
agent runs at a time: everything here is sequential.
"""
from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import logging
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import agents, board, notify, prompts, providers, workqueue
from .config import WORKSPACES, Config, Repo
from .github import GitHub, GitHubError, split_ref
from .sandbox import base_image
from .sandbox.vm import SandboxError
from .secrets import MissingSecret, Secrets

log = logging.getLogger(__name__)

KINDS = ("session", "prioritize", "login-check")
MIN_FREE_GB = 15        # don't start without this much free disk under state_dir
KEEP_RUNS_DAYS = 60
# Coding session results after which the run stops: the problem is in the
# environment, so later sessions would fail the same way.
STOP_RESULTS = {"blocked"}

# Keys for notify.needs_human, so each problem is reported once (plus a
# daily reminder) rather than at every check.
LOGIN = "claude-login"
RULESET = "ruleset-"     # + the repo's owner/name
BOARD = "kanban-board"

# The rules a repo's default branch must have (deploy/github-ruleset-main.json):
# no deletion, no force-push, changes only by pull request.
REQUIRED_RULES = ("deletion", "non_fast_forward", "pull_request")


class RunAborted(Exception):
    pass


@contextlib.contextmanager
def run_lock(cfg: Config):
    """Yield True if we got the run lock (no other run or login is going)."""
    with open(cfg.state() / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def new_context(cfg: Config, run_dir: Path) -> agents.RunContext:
    notify.configure(cfg.state())
    return agents.RunContext(cfg=cfg, secrets=Secrets.load(cfg.secrets_dir),
                             provider=providers.get(cfg), run_dir=run_dir,
                             deadline=time.monotonic() + cfg.run_limit_minutes * 60)


def run(cfg: Config, kind: str = "session", *, item: str | None = None) -> bool:
    """One run of the given kind; with `item` (owner/repo#N), code just that.

    Returns False if another run holds the lock.
    """
    with run_lock(cfg) as got:
        if not got:
            log.warning("another run is in progress; not starting")
            return False
        run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S") + f"_{kind if not item else 'item'}"
        run_dir = cfg.state("runs", run_id)
        handler = logging.FileHandler(run_dir / "run.log")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
        ctx = None
        try:
            log.info("run %s starting", run_id)
            _prune_old_runs(cfg)
            ctx = new_context(cfg, run_dir)
            gh = preflight(ctx)
            if kind == "login-check":
                return True
            if item:
                entries = [workqueue.Entry(1, *split_ref(item), "requested by hand")]
                results = code(ctx, gh, entries, reserve_minutes=0)
            elif kind == "prioritize":
                entries = prioritize(ctx, gh, "standalone")
                results = []
            else:
                entries = prioritize(ctx, gh, "opening")
                reserve = cfg.agents["prioritizer"].time_limit_minutes
                results = code(ctx, gh, entries, reserve_minutes=reserve)
                if results:
                    entries = prioritize(ctx, gh, "closing", results)
            summarize(ctx, gh, run_id, entries, results)
        except RunAborted as e:
            log.error("run aborted: %s", e)
        except Exception as e:  # noqa: BLE001 -- report anything unexpected, then stop
            log.exception("run failed")
            notify.needs_human(ctx.secrets if ctx else None,
                               f"run {run_id} crashed: {type(e).__name__}: {e}",
                               f"see {run_dir}/run.log in the factory's state directory")
        finally:
            logging.getLogger().removeHandler(handler)
            handler.close()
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

    def abort(what: str, fix: str, key: str):
        notify.needs_human(secrets, what, fix, key=key)
        raise RunAborted(what)

    try:
        gh = GitHub(secrets.get("github-token"))
    except MissingSecret as e:
        abort(str(e), "add it to the secrets directory as SECRETS.md describes", "github-token")
    for name in provider.credential_files().values():
        if not secrets.has(name):
            abort("the factory has no Claude login", provider.refresh_instructions(), LOGIN)

    try:
        log.info("GitHub token belongs to %s", gh.whoami())
    except GitHubError as e:
        abort(f"the GitHub token doesn't work ({e})",
              "make a new fine-grained token (SECRETS.md) and write it to `github-token`",
              "github-token")

    free = base_image.free_gb(cfg.state_dir)
    if free < MIN_FREE_GB:
        abort(f"only {free:.1f} GB free under the state directory (need {MIN_FREE_GB})",
              "free some disk on the host", "disk")

    check = agents.health_check(ctx)
    if not check.ok:
        if check.auth_failed:
            abort("the factory's Claude login was rejected (logged out or expired); "
                  "factory runs are on hold until it's renewed",
                  provider.refresh_instructions(), LOGIN)
        abort(f"the AI agent health check failed: {check.detail}",
              f"see {ctx.run_dir}/health-check.jsonl", "health-check")
    notify.resolved(secrets, LOGIN, "The factory's Claude login works again.")

    # Warnings: the run goes ahead, but a person should act soon.
    for warning in provider.credential_problems(secrets):
        notify.needs_human(secrets, warning, provider.refresh_instructions(), key=LOGIN + "-expiry")
    check_rulesets(ctx, gh)
    log.info("preflight ok")
    return gh


def check_rulesets(ctx: agents.RunContext, gh: GitHub) -> None:
    """Find repos whose default branch isn't protected; record them in ctx.unprotected.

    Agents act as the maintainer's account, so the ruleset is what stops
    them pushing to main. Each problem is reported (once, then daily) and
    the repo is left out of coding sessions until it's fixed. Repos no
    coding agent works on (workspace "none") aren't checked.
    """
    ctx.unprotected = set()
    for repo in [r for r in ctx.cfg.repos if r.workable]:
        problem = ruleset_problem(gh, repo.github)
        key = RULESET + repo.github.lower()
        if problem:
            ctx.unprotected.add(repo.github.lower())
            notify.needs_human(
                ctx.secrets, f"{repo.github}: {problem}; coding agents won't work on it",
                "add the ruleset as README.md (\"Protecting a repository\") describes", key=key)
        else:
            notify.resolved(ctx.secrets, key,
                            f"{repo.github}'s default branch is protected again.")


def ruleset_problem(gh: GitHub, repo: str) -> str:
    """What's wrong with a repo's default-branch protection, or "" if nothing."""
    try:
        branch = gh.default_branch(repo)
        rules = gh.branch_rules(repo, branch)
        # A rule the token's user can always bypass doesn't stop the agents
        # ("pull_requests_only" bypass still blocks direct pushes).
        bypassable = {rid for rid in {r.get("ruleset_id") for r in rules if r.get("ruleset_id")}
                      if gh.ruleset(repo, rid).get("current_user_can_bypass") == "always"}
    except GitHubError as e:
        return f"couldn't check its branch rules ({e})"
    have = {r.get("type") for r in rules if r.get("ruleset_id") not in bypassable}
    missing = [t for t in REQUIRED_RULES if t not in have]
    if missing:
        return f"`{branch}` lacks the ruleset rule(s) {', '.join(missing)}"
    return ""


# ── prioritize ────────────────────────────────────────────────────────────────

PASS_NOTES = {
    "opening": (
        "This is the **start of a work session**. When you finish, the controller "
        "gives the queue's items, in your order, to coding agents: one item per "
        "coding session, {max} sessions at most. Then you run again to close the "
        "session."),
    "closing": (
        "This is the **end of a work session**. The coding sessions that just ran:\n\n"
        "{results}\n\n"
        "Rank again in light of what they did and found, for the next session. The "
        "maintainer reads your queue during the day, before the next session, and "
        "can steer it then: this is the time to raise any priority calls the "
        "night's work made necessary (step 3), and to say in the queue file what "
        "changed since the session started."),
    "standalone": (
        "This run is **outside a work session**: no coding follows until the next "
        "session, which starts from a fresh ranking. Bring the queue up to date "
        "with whatever has changed (in particular the maintainer's comments)."),
}


def repo_row(repo: Repo) -> str:
    """The prioritizer's "can coding agents work on it?" cell for a repo."""
    text = f"{'yes' if repo.workable else 'no'}: {WORKSPACES[repo.workspace]}"
    if repo.not_faithful:
        text += ". Not faithful: " + "; ".join(f.rstrip(".") for f in repo.not_faithful)
    # A pipe would end the table cell early.
    return text.replace("|", "/")


def _previous_queue(cfg: Config) -> str:
    try:
        return (cfg.state() / "queue.md").read_text()
    except OSError:
        return "(none yet)"


def prioritize(ctx: agents.RunContext, gh: GitHub, pass_name: str,
               results: list[tuple] | None = None) -> list[workqueue.Entry]:
    cfg = ctx.cfg
    rows = "\n".join(f"| {r.github} | {repo_row(r)} |" for r in cfg.repos)
    clone = [{"repo": r.github, "dest": f"/work/repos/{r.name}"} for r in cfg.repos]
    note = PASS_NOTES[pass_name].format(
        max=cfg.max_coding_sessions,
        results="\n".join(f"- {e.ref}: {r}" for e, r in results or []) or "- (none)")
    view = board_before(ctx, gh)
    board_section = "" if view is None else prompts.fragment(
        "board", BOARD=board.describe(view.cards, view.statuses),
        OVERRIDES="\n".join(o.describe() for o in view.overrides) or "(none)",
        STATUSES=", ".join(view.statuses), SETTABLE=", ".join(view.settable),
        SIZES=", ".join(view.sizes), BOARD_FILE="/run/factory/out/board.json")
    prompt = prompts.render(
        cfg, "prioritizer",
        PASS_NOTE=note,
        REPOS_TABLE=rows,
        FACTORY_REPO=cfg.factory_repo or "(not on GitHub yet)",
        QUEUE_ISSUE=cfg.queue_issue or "(none set up yet)",
        PREVIOUS_QUEUE=_previous_queue(cfg),
        OUTPUT_FILE="/run/factory/out/queue.md",
        MAX_ITEMS=str(max(5, cfg.max_coding_sessions * 2)),
        BOARD_SECTION=board_section,
    )
    label = f"prioritizer-{pass_name}"
    outcome = agents.run_in_container(ctx, agents.AGENT_TYPES["prioritizer"], label=label,
                                      prompt=prompt, workdir="/work", clone=clone)
    _check_session(ctx, outcome, f"prioritization agent ({pass_name})")

    queue_file = ctx.run_dir / label / "out" / "queue.md"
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
    if view is not None:
        board_after(ctx, view, ctx.run_dir / label / "out" / "board.json")
    return entries


def _check_session(ctx: agents.RunContext, outcome: agents.Outcome, who: str) -> None:
    s = outcome.session
    if s.auth_failed:
        notify.needs_human(ctx.secrets, f"the {who} was logged out of Claude mid-run; "
                           "factory runs are on hold until the login is renewed",
                           ctx.provider.refresh_instructions(), key=LOGIN)
        raise RunAborted(f"{who}: login refused")
    log.info("%s finished: ok=%s result=%s %s", who, s.ok, outcome.result or "(none)", s.detail)
    if s.text:
        log.info("%s summary:\n%s", who, s.text)


# ── code ─────────────────────────────────────────────────────────────────────

def code(ctx: agents.RunContext, gh: GitHub, entries: list[workqueue.Entry],
         reserve_minutes: int) -> list[tuple]:
    """Coding sessions down the queue. Returns [(entry, result string)].

    reserve_minutes is kept free at the end of the run (for the closing
    prioritization).
    """
    cfg = ctx.cfg
    results = []
    for entry in entries:
        if len(results) >= cfg.max_coding_sessions:
            log.info("session limit (%d) reached", cfg.max_coding_sessions)
            break
        if ctx.minutes_left() - reserve_minutes < cfg.min_minutes_for_session:
            log.info("not enough time left for another coding session")
            break
        repo = cfg.repo(entry.repo)
        if repo is None or not repo.workable:
            log.info("skipping %s: coding agents can't work on that repo", entry.ref)
            continue
        if repo.github.lower() in ctx.unprotected:
            log.warning("skipping %s: its default branch isn't protected by a ruleset", entry.ref)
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
            cfg, "coder", REPO=repo.github, REPO_NAME=repo.name,
            WORKSPACE=workspace_prompt(repo),
            ITEM_REF=entry.ref, ITEM_NUMBER=str(entry.number), ITEM_KIND=kind,
            ITEM_TITLE=item.get("title", ""), ITEM_URL=item.get("html_url", ""),
            ITEM_NOTE=entry.note or "(no reason given)")
        log.info("coding session %d: %s (%s, in a %s)", n, entry.ref, kind, repo.workspace)
        coder = agents.AGENT_TYPES["coder"]
        started = _github_time()
        try:
            if repo.workspace == "container":
                outcome = agents.run_in_container(
                    ctx, coder, label=f"coder-{n}", prompt=prompt, workdir=f"/work/{repo.name}",
                    clone=[{"repo": repo.github, "dest": f"/work/{repo.name}"}])
            else:       # "vm" or "generic": both are sandbox VMs
                outcome = agents.run_in_sandbox(ctx, coder, label=f"coder-{n}",
                                                prompt=prompt, repo=repo)
        except SandboxError as e:
            notify.needs_human(ctx.secrets, f"a sandbox VM failed for {entry.ref}: {e}",
                               f"see {ctx.run_dir}/run.log; try `factoryctl sandbox --repo {repo.name}`",
                               key="sandbox")
            results.append((entry, "sandbox-failed"))
            break
        _check_session(ctx, outcome, f"coding agent ({entry.ref})")
        if repo.github.lower() == cfg.factory_repo.lower():
            check_policy_files(ctx, gh, repo.github, started)
        result = "timeout" if outcome.timed_out else (outcome.result or "no-result")
        results.append((entry, result))
        if cfg.project:
            board.release(cfg.state(), [entry.ref])
        if result in STOP_RESULTS:
            log.info("stopping: session ended %s", result)
            break
    return results


def workspace_prompt(repo: Repo) -> str:
    """The coder prompt's "Where you are" section, for the repo's workspace."""
    values = {"REPO_NAME": repo.name}
    if repo.in_vm:
        values.update(VM_NAME=repo.vm_name, FQDN=repo.fqdn, SVC_USER=repo.svc_user)
    if repo.workspace == "generic":
        values["NOT_FAITHFUL"] = "\n".join(f"- {line}" for line in repo.not_faithful)
    return prompts.fragment(f"workspaces/{repo.workspace}", **values)


def _github_time() -> str:
    """Now, in the form GitHub's timestamps take (they compare as strings)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


POLICY_MARK = "<!-- factory-policy-check {sha} -->"


def check_policy_files(ctx: agents.RunContext, gh: GitHub, repo: str, since: str) -> None:
    """After a coding session on the factory repo: flag PRs it touched that
    change the policy file or the code that enforces it ([policy] in
    config/autonomy.toml). Comments once per PR head commit."""
    policy = ctx.cfg.autonomy.get("policy", {})
    protected = [] if policy.get("allowed") else policy.get("protected_paths", [])
    flagged = policy.get("flag_paths", [])
    try:
        for pr in gh.open_pulls(repo):
            if pr["updated_at"] < since:
                break           # sorted by update time: the rest are older
            n, sha = pr["number"], pr["head"]["sha"]
            files = gh.pull_files(repo, n)
            hit_protected = [f for f in files if any(fnmatch.fnmatch(f, p) for p in protected)]
            hit_flagged = [f for f in files if any(fnmatch.fnmatch(f, p) for p in flagged)]
            if not hit_flagged and not hit_protected:
                continue
            mark = POLICY_MARK.format(sha=sha)
            if any(mark in (c.get("body") or "") for c in gh.comments(repo, n)):
                continue
            lines = ["🤖 **Factory controller**", "", mark]
            if hit_protected:
                lines += ["**This PR changes the factory's autonomy policy, which agents may "
                          "not change** (`[policy]` in `config/autonomy.toml`):", ""]
                lines += [f"- `{f}`" for f in hit_protected]
                lines += ["", "Labelled Blocked for the maintainer's decision.", ""]
            others = [f for f in hit_flagged if f not in hit_protected]
            if others:
                lines += ["**Touches guardrails:** this PR changes code that enforces the "
                          "factory's policy (`flag_paths` in `config/autonomy.toml`):", ""]
                lines += [f"- `{f}`" for f in others]
            gh.comment(repo, n, "\n".join(lines))
            if hit_protected:
                gh.add_labels(repo, n, ["Blocked"])
                notify.post(ctx.secrets, f"A coding agent's PR changes the factory's autonomy "
                            f"policy, which agents may not change: {pr['html_url']}")
            log.info("policy check: %s#%d changes %s", repo, n, ", ".join(hit_protected + others))
    except GitHubError as e:
        log.error("couldn't check %s's PRs against the policy: %s", repo, e)


# ── the kanban board ─────────────────────────────────────────────────────────

def open_project(cfg: Config, gh: GitHub) -> board.Project:
    return board.Project(gh, cfg.project_owner, cfg.project)


def board_sync(cfg: Config) -> None:
    """Scheduled: add new open items to the board. Only logs failures: the
    next prioritizer pass syncs too, and reports a board that stays broken."""
    if not cfg.project:
        return
    with run_lock(cfg) as got:
        if not got:
            log.info("board sync: a run is going; skipping")
            return
        try:
            gh = GitHub(Secrets.load(cfg.secrets_dir).get("github-token"))
            board.sync(open_project(cfg, gh), [r.github for r in cfg.repos])
        except (MissingSecret, GitHubError, board.BoardError) as e:
            log.error("board sync failed: %s", e)


@dataclass
class BoardView:
    """The board as a prioritizer pass found it."""
    project: board.Project
    cards: list[board.Card]
    overrides: list[board.Override]
    statuses: list[str]          # every column, in the board's order
    settable: list[str]          # the columns the prioritizer may use
    sizes: list[str]


def board_before(ctx: agents.RunContext, gh: GitHub) -> BoardView | None:
    """Before a prioritizer pass: sync, read the board, find the maintainer's moves.

    None if there is no board, or it can't be read (the pass then goes ahead
    without it, and leaves the board alone).
    """
    cfg = ctx.cfg
    if not cfg.project:
        return None
    try:
        project = open_project(cfg, gh)
        board.sync(project, [r.github for r in cfg.repos])
        cards = project.load()
        overrides = board.update_overrides(cfg.state(), cards)
    except (GitHubError, board.BoardError) as e:
        _board_failed(ctx, f"couldn't read the kanban board: {e}")
        return None
    if overrides:
        log.info("board: the maintainer's moves:\n%s", "\n".join(o.describe() for o in overrides))
    statuses = list(project.options(board.STATUS).values())
    return BoardView(project, cards, overrides, statuses,
                     [s for s in statuses if s.lower() in board.SETTABLE],
                     list(project.options(board.SIZE).values()))


def board_after(ctx: agents.RunContext, view: BoardView, wanted_file: Path) -> None:
    """After a prioritizer pass: apply its board.json, then snapshot the board."""
    cfg = ctx.cfg
    try:
        wanted = board.parse_wanted(wanted_file.read_text()) if wanted_file.exists() else []
    except (ValueError, board.BoardError) as e:
        log.error("board: ignoring the prioritizer's board.json: %s", e)
        wanted = []
    if not wanted_file.exists():
        log.warning("board: the prioritizer wrote no board.json; the board keeps its state")
    try:
        cards = view.project.load()     # as it is now: the prioritizer took a while
        plan = board.plan(cards, wanted, view.overrides,
                          view.project.options(board.STATUS), view.project.options(board.SIZE))
        for why in plan.skipped:
            log.info("board: left alone: %s", why)
        calls = board.apply(view.project, cards, plan)
        log.info("board: %d change(s); Ready is %s", calls,
                 ", ".join(c.ref for c in plan.order) or "(empty)")
        board.save_snapshot(cfg.state(), view.project.load())
    except (GitHubError, board.BoardError) as e:
        _board_failed(ctx, f"couldn't update the kanban board: {e}")
        return
    notify.resolved(ctx.secrets, BOARD, "The kanban board can be read and written again.")


def _board_failed(ctx: agents.RunContext, what: str) -> None:
    log.error("%s", what)
    notify.needs_human(ctx.secrets, what + "; the run goes on without it",
                       "check the GitHub token still has organization Projects: Read and write, "
                       "and `[github] project` in config/factory.toml", key=BOARD)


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
