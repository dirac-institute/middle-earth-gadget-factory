"""Factory runs.

A run is one of these kinds (each started by the scheduler, or by hand with
`factoryctl run-now`):

    session       a work session: prioritize, then coding sessions down the
                  kanban board's Ready column, then prioritize again, so the
                  board the maintainer sees during the day reflects the
                  night's work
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
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import accounting, agents, board, notify, prompts, providers, usage, workqueue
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


def new_context(cfg: Config, run_dir: Path, kind: str = "manual") -> agents.RunContext:
    notify.configure(cfg.state())
    secrets, provider = Secrets.load(cfg.secrets_dir), providers.get(cfg)
    return agents.RunContext(cfg=cfg, secrets=secrets, provider=provider, run_dir=run_dir,
                             deadline=time.monotonic() + cfg.run_limit_minutes * 60,
                             meter=usage.Meter(cfg, provider, secrets, run_dir.name),
                             ledger=accounting.Ledger(run_dir.name, kind, cfg.run_limit_minutes))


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
        ctx, ended = None, "aborted"
        try:
            log.info("run %s starting", run_id)
            _prune_old_runs(cfg)
            ctx = new_context(cfg, run_dir, kind if not item else "item")
            gh = preflight(ctx)
            if kind == "login-check":
                return True
            if item:
                # The board isn't needed to code one named item; its card
                # is moved if the board can be read.
                project = open_board(ctx, gh, required=False)
                entries = [workqueue.Entry(*split_ref(item), "requested by hand")]
                results = code(ctx, gh, project, lambda: entries, reserve_minutes=0)
            else:
                project = open_board(ctx, gh, required=True)
                if kind == "prioritize":
                    prioritize(ctx, project, "standalone")
                    results = []
                else:
                    prioritize(ctx, project, "opening")
                    reserve = cfg.agents["prioritizer"].time_limit_minutes
                    results = code(ctx, gh, project, board_queue(cfg, project),
                                   reserve_minutes=reserve)
                    if results:
                        prioritize(ctx, project, "closing", results)
            ended = "ok"
            summarize(ctx, run_id, results)
        except RunAborted as e:
            log.error("run aborted: %s", e)
        except Exception as e:  # noqa: BLE001 -- report anything unexpected, then stop
            ended = "crashed"
            log.exception("run failed")
            notify.needs_human(ctx.secrets if ctx else None,
                               f"run {run_id} crashed: {type(e).__name__}: {e}",
                               f"see {run_dir}/run.log in the factory's state directory")
        finally:
            # A run's line in usage.jsonl: every run that ran an agent
            # session or got as far as its summary (not login checks).
            reached = ended == "ok" and kind != "login-check"
            if ctx and ctx.ledger and (ctx.ledger.sessions or reached):
                ctx.ledger.write(cfg.state(), ctx.meter.run_used() if ctx.meter else None, ended)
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
        "gives the cards in Ready, top first, to coding agents: one item per "
        "coding session, {max} sessions at most. Then you run again to close the "
        "session."),
    "closing": (
        "This is the **end of a work session**. The coding sessions that just ran "
        "(their result, and the column the controller moved each card to):\n\n"
        "{results}\n\n"
        "Rank again in light of what they did and found, for the next session. The "
        "maintainer looks at the board during the day, before the next session, and "
        "can steer it then: this is the time to raise any priority calls the "
        "night's work made necessary (step 3)."),
    "standalone": (
        "This run is **outside a work session**: no coding follows until the next "
        "session, which starts from a fresh ranking. Bring the board up to date "
        "with whatever has changed (in particular the maintainer's moves and comments)."),
}


def repo_row(repo: Repo) -> str:
    """The prioritizer's "can coding agents work on it?" cell for a repo."""
    text = f"{'yes' if repo.workable else 'no'}: {WORKSPACES[repo.workspace]}"
    if repo.not_faithful:
        text += ". Not faithful: " + "; ".join(f.rstrip(".") for f in repo.not_faithful)
    # A pipe would end the table cell early.
    return text.replace("|", "/")


def describe_results(results: list[tuple]) -> str:
    return "\n".join(f"- {e.ref}: {r}" + (f", moved to {where}" if where else "")
                     for e, r, where in results) or "- (none)"


def prioritize(ctx: agents.RunContext, project: board.Project, pass_name: str,
               results: list[tuple] | None = None) -> None:
    """One prioritizer pass: it ranks the work and the controller writes it to
    the board. A board that can't be read skips the pass (reported)."""
    cfg = ctx.cfg
    view = board_before(ctx, project)
    if view is None:
        return
    rows = "\n".join(f"| {r.github} | {repo_row(r)} |" for r in cfg.repos)
    clone = [{"repo": r.github, "dest": f"/work/repos/{r.name}"} for r in cfg.repos]
    note = PASS_NOTES[pass_name].format(max=cfg.max_coding_sessions,
                                        results=describe_results(results or []))
    prompt = prompts.render(
        cfg, "prioritizer",
        PASS_NOTE=note,
        REPOS_TABLE=rows,
        FACTORY_REPO=cfg.factory_repo or "(not on GitHub yet)",
        BOARD=board.describe(view.cards, view.statuses, board.load_notes(cfg.state())),
        OVERRIDES="\n".join(o.describe() for o in view.overrides) or "(none)",
        STATUSES=", ".join(view.statuses), SETTABLE=", ".join(view.settable),
        SIZES=", ".join(view.sizes), BOARD_FILE="/run/factory/out/board.json",
        ACTUALS=accounting.actuals_table(accounting.load(cfg.state_dir)),
        MAX_SESSIONS=str(cfg.max_coding_sessions),
    )
    label = f"prioritizer-{pass_name}"
    room = ctx.meter.check(["prioritizer"])
    if not room.ok:
        log.warning("skipping the prioritizer pass (%s): %s", pass_name, room.why)
        return
    t0 = time.monotonic()
    outcome = agents.run_in_container(ctx, agents.AGENT_TYPES["prioritizer"], label=label,
                                      prompt=prompt, workdir="/work", clone=clone)
    plan = ctx.meter.record("prioritizer", label, room.reading)
    ctx.ledger.add(kind="prioritizer", label=label, minutes=(time.monotonic() - t0) / 60,
                   result=outcome.result or "no-result", session=outcome.session, plan=plan)
    _check_session(ctx, outcome, f"prioritization agent ({pass_name})")
    board_after(ctx, view, ctx.run_dir / label / "out" / "board.json")


def _check_session(ctx: agents.RunContext, outcome: agents.Outcome, who: str) -> None:
    s = outcome.session
    if s.auth_failed:
        notify.needs_human(ctx.secrets, f"the {who} was logged out of Claude mid-run; "
                           "factory runs are on hold until the login is renewed",
                           ctx.provider.refresh_instructions(), key=LOGIN)
        raise RunAborted(f"{who}: login refused")
    log.info("%s finished: ok=%s result=%s%s %s", who, s.ok, outcome.result or "(none)",
             f" (stopped: {outcome.stopped})" if outcome.stopped else "", s.detail)
    if s.text:
        log.info("%s summary:\n%s", who, s.text)


# ── code ─────────────────────────────────────────────────────────────────────

def board_queue(cfg: Config, project: board.Project):
    """The work queue, read from the board each time it's called: Ready, top first."""
    return lambda: workqueue.from_board(project.load(), board.load_notes(cfg.state()))


def code(ctx: agents.RunContext, gh: GitHub, project: board.Project | None, queue,
         reserve_minutes: int) -> list[tuple]:
    """Coding sessions down the queue. Returns [(entry, result, column moved to)].

    queue() returns the entries in order; it is called again before each
    session (for the board, so the maintainer's latest moves count), and the
    first entry not tried yet in this run is taken. With a project, each
    item's card goes to In progress for its session and then to the column
    its result calls for. reserve_minutes is kept free at the end of the run
    (for the closing prioritization; with it, the plan-usage gate keeps
    room for that pass too).
    """
    cfg = ctx.cfg
    results, tried = [], set()
    while True:
        if len(results) >= cfg.max_coding_sessions:
            log.info("session limit (%d) reached", cfg.max_coding_sessions)
            break
        if ctx.minutes_left() - reserve_minutes < cfg.min_minutes_for_session:
            log.info("not enough time left for another coding session")
            break
        try:
            entry = next((e for e in queue() if e.ref.lower() not in tried), None)
        except (GitHubError, board.BoardError) as e:
            _board_failed(ctx, f"couldn't read the work queue from the kanban board: {e}")
            break
        if entry is None:
            log.info("nothing more in the queue")
            break
        tried.add(entry.ref.lower())
        repo = cfg.repo(entry.repo)
        if repo is None or not repo.workable:
            log.info("skipping %s: coding agents can't work on that repo", entry.ref)
            continue
        if repo.github.lower() in ctx.unprotected:
            log.warning("skipping %s: its default branch isn't protected by a ruleset", entry.ref)
            continue
        room = ctx.meter.check(["coder"] + (["prioritizer"] if reserve_minutes else []))
        if not room.ok:
            log.info("stopping: %s", ctx.meter.stopped)
            break
        try:
            item = gh.item(entry.repo, entry.number)
        except GitHubError as e:
            log.error("skipping %s: %s", entry.ref, e)
            continue
        if item.get("state") != "open":
            log.info("skipping %s: it's %s", entry.ref, item.get("state"))
            continue
        blockers = []
        if "pull_request" not in item:
            try:
                blockers = gh.open_blockers(entry.repo, entry.number)
            except GitHubError as e:
                log.warning("couldn't read %s's dependencies (%s); working on it anyway",
                            entry.ref, e)
                blockers = []
            if blockers:
                # The prioritizer judged it workable anyway (say, stacked on a
                # nearly-done PR); the coder is told, and builds on them.
                log.info("%s is blocked by open %s; working on it as ranked",
                         entry.ref, ", ".join(blockers))

        n = len(results) + 1
        label = f"coder-{n}"
        kind = "pull request" if "pull_request" in item else "issue"
        prompt = prompts.render(
            cfg, "coder", REPO=repo.github, REPO_NAME=repo.name,
            WORKSPACE=workspace_prompt(repo),
            ITEM_REF=entry.ref, ITEM_NUMBER=str(entry.number), ITEM_KIND=kind,
            ITEM_TITLE=item.get("title", ""), ITEM_URL=item.get("html_url", ""),
            ITEM_NOTE=entry.note or "(no reason given)",
            ITEM_BLOCKERS=", ".join(blockers) or "none")
        log.info("coding session %d: %s (%s, in a %s)", n, entry.ref, kind, repo.workspace)
        card = start_card(ctx, project, entry)
        coder = agents.AGENT_TYPES["coder"]
        started, t0 = _github_time(), time.monotonic()

        def account(result: str, session=None) -> str:
            # Record the session (plan usage, then the ledger); returns what
            # it took, for the comment on the item.
            plan = ctx.meter.record("coder", label, room.reading, item=entry.ref)
            rec = ctx.ledger.add(kind="coder", label=label, item=entry.ref,
                                 size=card.size if card else "", result=result,
                                 minutes=(time.monotonic() - t0) / 60, session=session, plan=plan)
            return accounting.session_note(rec)
        try:
            if repo.workspace == "container":
                outcome = agents.run_in_container(
                    ctx, coder, label=label, prompt=prompt, workdir=f"/work/{repo.name}",
                    clone=[{"repo": repo.github, "dest": f"/work/{repo.name}"}])
            else:       # "vm" or "generic": both are sandbox VMs
                outcome = agents.run_in_sandbox(ctx, coder, label=label,
                                                prompt=prompt, repo=repo)
        except SandboxError as e:
            took = account("sandbox-failed")
            notify.needs_human(ctx.secrets, f"a sandbox VM failed for {entry.ref}: {e}",
                               f"see {ctx.run_dir}/run.log; try `factoryctl sandbox --repo {repo.name}`",
                               key="sandbox")
            where = finish_card(ctx, gh, project, card, entry, item, "sandbox-failed", took)
            results.append((entry, "sandbox-failed", where))
            break
        result = outcome.stopped or outcome.result or "no-result"
        took = account(result, outcome.session)
        _check_session(ctx, outcome, f"coding agent ({entry.ref})")
        if repo.github.lower() == cfg.factory_repo.lower():
            check_policy_files(ctx, gh, repo.github, started)
        where = finish_card(ctx, gh, project, card, entry, item, result, took)
        results.append((entry, result, where))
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


def open_board(ctx: agents.RunContext, gh: GitHub, *, required: bool) -> board.Project | None:
    """The kanban board for this run. If it can't be opened, that's reported;
    then a run that needs it (it holds the work queue) is aborted, and one
    that doesn't goes on with None."""
    cfg = ctx.cfg
    if not cfg.project and not required:
        return None
    try:
        if not cfg.project:
            raise board.BoardError("no board is configured ([github] project)")
        return open_project(cfg, gh)
    except (GitHubError, board.BoardError) as e:
        what = f"couldn't open the kanban board: {e}"
        if not required:
            _board_failed(ctx, what)
            return None
        _board_failed(ctx, what, goes_on=False)
        raise RunAborted(what) from e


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


def board_before(ctx: agents.RunContext, project: board.Project) -> BoardView | None:
    """Before a prioritizer pass: sync, read the board, find the maintainer's moves.

    None if it can't be read (reported; the pass is then skipped).
    """
    cfg = ctx.cfg
    try:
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
        wanted = board.parse_wanted(wanted_file.read_text()) if wanted_file.exists() else None
    except (ValueError, board.BoardError) as e:
        log.error("board: ignoring the prioritizer's board.json: %s", e)
        wanted = None
    if wanted is None:
        log.warning("board: no usable board.json from the prioritizer; the board keeps its state")
    else:
        board.save_notes(cfg.state(), wanted)
    try:
        cards = view.project.load()     # as it is now: the prioritizer took a while
        plan = board.plan(cards, wanted or [], view.overrides,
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


def start_card(ctx: agents.RunContext, project: board.Project | None,
               entry: workqueue.Entry) -> board.Card | None:
    """Move the entry's card to In progress as its coding session starts.
    Returns the card, or None if there's no card to move (or no board)."""
    if project is None:
        return None
    try:
        card = next((c for c in project.load() if c.ref.lower() == entry.ref.lower()), None)
        if card is None or not card.open or card.status.lower() in board.LOCKED:
            log.info("board: %s has no card the factory may move", entry.ref)
            return None
        name = project.options(board.STATUS)[board.IN_PROGRESS.lower()]
        project.set(card.id, board.STATUS, name)
        board.record_move(ctx.cfg.state(), card, name)
        log.info("board: %s moved to %s", entry.ref, name)
        return card
    except (GitHubError, board.BoardError, KeyError) as e:
        _board_failed(ctx, f"couldn't move {entry.ref} to In progress: {e}")
        return None


def finish_card(ctx: agents.RunContext, gh: GitHub, project: board.Project | None,
                card: board.Card | None, entry: workqueue.Entry, item: dict,
                result: str, took: str = "") -> str:
    """After a coding session: move its card on by the result, and say so on
    the item (the run's record of the session), with what it took. Returns
    the column it was moved to, or "" if it wasn't moved."""
    where, moved = "", ""
    if card is not None:
        try:
            live = next((c for c in project.load() if c.id == card.id), None)
            in_progress = project.options(board.STATUS)[board.IN_PROGRESS.lower()]
            if live is None or not live.open or live.status != in_progress:
                # Closed, or moved by the maintainer during the session: leave it.
                where = f"left in {live.status}" if live and live.open else ""
            else:
                labels, has_pr = item_labels(gh, entry, item)
                target = board.result_column(result, labels, has_pr)
                moved = project.options(board.STATUS)[target.lower()]
                project.set(card.id, board.STATUS, moved)
                board.record_move(ctx.cfg.state(), card, moved)
                where = f"moved to {moved}"
            log.info("board: %s %s", entry.ref, where or "is closed")
        except (GitHubError, board.BoardError, KeyError) as e:
            _board_failed(ctx, f"couldn't move {entry.ref} on after its session: {e}")
    text = (f"🤖 **Factory controller**\n\nA coding session on this "
            f"(run `{ctx.run_dir.name}`) ended **{result}**.")
    if where:
        text += f" Its card was {where} on the board."
    if took:
        text += f" It took {took}."
    try:
        gh.comment(entry.repo, entry.number, text)
    except GitHubError as e:
        log.error("couldn't comment on %s: %s", entry.ref, e)
    return moved


def item_labels(gh: GitHub, entry: workqueue.Entry, item: dict) -> tuple[set[str], bool]:
    """The lower-case labels on an item and on the open PRs that refer to it
    ("Closes #N", "Part of #N"), and whether it has such a PR (or is one)."""
    labels = {lb["name"].lower() for lb in item.get("labels", [])}
    if "pull_request" in item:
        return labels, True
    # "#N" on its own (not other/repo#N), or this repo's full reference or URL.
    short = re.compile(rf"(?<![\w/])#{entry.number}\b")
    full = re.compile(rf"{re.escape(entry.repo)}(?:#|/issues/){entry.number}\b", re.IGNORECASE)
    prs = [pr for pr in gh.open_pulls(entry.repo)
           if short.search(pr.get("body") or "") or full.search(pr.get("body") or "")]
    for pr in prs:
        labels |= {lb["name"].lower() for lb in pr.get("labels", [])}
    return labels, bool(prs)


def _board_failed(ctx: agents.RunContext, what: str, goes_on: bool = True) -> None:
    log.error("%s", what)
    notify.needs_human(ctx.secrets, what + ("; the run goes on without it" if goes_on else ""),
                       "check the GitHub token still has organization Projects: Read and write, "
                       "and `[github] project` in config/factory.toml", key=BOARD)


# ── summarize ────────────────────────────────────────────────────────────────

def summarize(ctx: agents.RunContext, run_id: str, results: list[tuple]) -> None:
    """The run in a few lines, to Slack. (Each item worked also got a comment.)"""
    lines = [f"Factory run {run_id}: {len(results)} coding session(s)."]
    if results:
        lines.append(describe_results(results))
    if ctx.ledger:
        lines.append(ctx.ledger.totals_line(ctx.meter.run_used() if ctx.meter else None))
    if ctx.meter:
        lines.append(ctx.meter.summary())
    lines = [line for line in lines if line]
    text = "\n".join(lines)
    log.info("%s", text)
    if ctx.cfg.post_run_summary:
        notify.post(ctx.secrets, text)
