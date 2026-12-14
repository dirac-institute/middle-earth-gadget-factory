"""factoryctl: the factory's command line. Run it as bin/factoryctl.

In the controller container (podman exec -it gadget-factory factoryctl ...):

    factoryctl scheduler                the container's main process: scheduled runs
    factoryctl run-now                  a work session now (refuses if a run is going)
    factoryctl run-now --prioritize-only
    factoryctl run-now --item owner/repo#N
                                        skip prioritization; one coding session on N
    factoryctl check                    preflight only: secrets, GitHub, AI login, disk,
                                        rulesets
    factoryctl login [--sso]            log the factory in to Claude (interactive; needs
                                        `podman exec -it`), and save the login
    factoryctl prepare                  build the agent image and the sandbox base image
    factoryctl sandbox --repo NAME      boot a sandbox VM for a repo and hold it, to
                                        look around by hand (Ctrl-C ends it)
    factoryctl notify "text"            send a Slack message (tests the webhook)
    factoryctl usage [N]                the Claude plan usage now, the last N agent
                                        sessions' (default 14), and what coding
                                        sessions took by size
    factoryctl show-prompt AGENT [--workspace vm|generic|container]
                                        print an agent's prompt with sample values
"""
from __future__ import annotations

import argparse
import functools
import logging
import sys
import time

# Print each line as it's written, even when not on a terminal (podman
# exec without -t, logs): these commands report progress as they go.
print = functools.partial(print, flush=True)  # noqa: A001

from . import accounting, agents, config, containers, cycle, notify, prompts, providers, scheduler, usage
from .sandbox import base_image
from .secrets import Secrets


def cmd_check(cfg, args) -> int:
    with cycle.run_lock(cfg) as got:
        if not got:
            print("a run is in progress; try again later")
            return 1
        ctx = cycle.new_context(cfg, cfg.state("runs", "manual-check"))
        try:
            cycle.preflight(ctx)
        except cycle.RunAborted as e:
            print(f"check FAILED: {e}")
            return 1
    if ctx.unprotected:
        # Not fatal (the run goes on without them), but worth saying here.
        print("check ok, but coding agents will skip these repos (no ruleset on main): "
              + ", ".join(sorted(ctx.unprotected)))
        return 0
    print("check ok")
    return 0


def cmd_login(cfg, args) -> int:
    """Log the factory in to Claude in an agent container, then save the login."""
    import tempfile
    from pathlib import Path

    with cycle.run_lock(cfg) as got:
        if not got:
            print("a run is in progress (and would race with the login); try again later")
            return 1
        ctx = cycle.new_context(cfg, cfg.state("runs", "manual-login"))
        provider = ctx.provider
        print("Logging the factory in to Claude. This must be a login of its own: don't")
        print("reuse one you use elsewhere (see SECRETS.md). Follow the prompts below.\n")
        with tempfile.TemporaryDirectory(prefix="factory-login-", dir="/dev/shm") as tmp:
            state = Path(tmp) / "state"
            empty = Path(tmp) / "empty"
            state.mkdir()
            empty.mkdir()
            containers.run_agent(cfg, name="factory-login", run_dir=empty, secrets_dir=empty,
                                 transcript=Path(tmp) / "unused", timeout_s=0,
                                 state_dir=(state, f"/root/{provider.state_dir}"),
                                 interactive_argv=provider.login_argv(args.sso))
            for rel, name in provider.credential_files().items():
                path = state / Path(rel).relative_to(provider.state_dir)
                text = path.read_text().strip() if path.exists() else ""
                if not provider.valid_credentials(name, text):
                    print(f"\nNo usable login was saved ({rel} is missing or incomplete).")
                    return 1
                ctx.secrets.write_back(name, text)
        print(f"\nSaved the login to {cfg.secrets_dir}. Checking it works...")
        try:
            cycle.preflight(ctx)
        except cycle.RunAborted as e:
            print(f"The check FAILED: {e}")
            return 1
    notify.post(ctx.secrets, "The factory was logged in to Claude again.")
    print("Logged in and working.")
    return 0


def cmd_prepare(cfg, args) -> int:
    print("agent image:", containers.ensure_agent_image(cfg))
    print("sandbox base image:", base_image.ensure(cfg))
    return 0


def cmd_sandbox(cfg, args) -> int:
    repo = next((r for r in cfg.repos if r.name == args.repo), None)
    if repo is None or not repo.in_vm:
        print(f"no repo named {args.repo!r} with a sandbox VM workspace")
        return 1
    with agents.open_sandbox(cfg, repo, f"factory-manual-{repo.vm_name}") as vm:
        print("Sandbox is up. From another shell on the host:")
        print(f"  podman exec -it gadget-factory ssh -o StrictHostKeyChecking=no "
              f"-o UserKnownHostsFile=/dev/null -i {vm.key} -p {vm.port} root@127.0.0.1")
        print("No secrets are in this VM. Ctrl-C here destroys it.")
        try:
            while vm.proc.poll() is None:
                time.sleep(5)
        except KeyboardInterrupt:
            pass
    return 0


def _sample_repo(workspace: str) -> config.Repo:
    """A made-up repo in the given workspace, for show-prompt."""
    vm = dict(vm_name="host", fqdn="host.example.edu", svc_user="astro-host")
    extra = {"vm": vm, "generic": dict(not_faithful=["(the repo's not_faithful list)"])}
    return config.Repo(name="repo", github="owner/repo", workspace=workspace,
                       **extra.get(workspace, {}))


def cmd_show_prompt(cfg, args) -> int:
    samples = {
        "prioritizer": dict(PASS_NOTE=cycle.PASS_NOTES["opening"].format(max=3, results=""),
                            REPOS_TABLE="| owner/repo | yes |", FACTORY_REPO=cfg.factory_repo,
                            BOARD="**Ready** (1) (top = rank 1)\n- owner/repo#1 (size S): example",
                            OVERRIDES="(none)",
                            STATUSES="Backlog, Triage, Ready, Blocked, In progress, "
                                     "Needs review, Done",
                            SETTABLE="Triage, Ready, Blocked, Needs review",
                            SIZES="XS, S, M, L, XL",
                            BOARD_FILE="/run/factory/out/board.json",
                            # The real table, from this factory's records.
                            ACTUALS=accounting.actuals_table(accounting.load(cfg.state_dir)),
                            MAX_SESSIONS=str(cfg.max_coding_sessions)),
        "coder": dict(REPO="owner/repo", REPO_NAME="repo",
                      WORKSPACE=cycle.workspace_prompt(_sample_repo(args.workspace)),
                      ITEM_REF="owner/repo#1", ITEM_NUMBER="1", ITEM_KIND="issue",
                      ITEM_TITLE="Example", ITEM_URL="https://github.com/owner/repo/issues/1",
                      ITEM_NOTE="example", ITEM_BLOCKERS="none"),
    }
    print(prompts.render(cfg, args.agent, **samples[args.agent]))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factoryctl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scheduler")
    p = sub.add_parser("run-now")
    p.add_argument("--item", help="owner/repo#N: skip prioritization, work on this")
    p.add_argument("--prioritize-only", action="store_true")
    sub.add_parser("check")
    p = sub.add_parser("login")
    p.add_argument("--sso", action="store_true", help="log in with single sign-on")
    sub.add_parser("prepare")
    p = sub.add_parser("sandbox")
    p.add_argument("--repo", required=True)
    p = sub.add_parser("notify")
    p.add_argument("text")
    p = sub.add_parser("usage")
    p.add_argument("n", nargs="?", type=int, default=14, help="how many recent sessions")
    p = sub.add_parser("show-prompt")
    p.add_argument("agent", choices=sorted(agents.AGENT_TYPES))
    p.add_argument("--workspace", choices=["vm", "generic", "container"], default="vm",
                   help="for the coder: which workspace section to show")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()

    if args.cmd == "scheduler":
        scheduler.main(cfg)
        return 0
    if args.cmd == "run-now":
        kind = "prioritize" if args.prioritize_only else "session"
        return 0 if cycle.run(cfg, kind, item=args.item) else 1
    if args.cmd == "notify":
        return 0 if notify.post(Secrets.load(cfg.secrets_dir), args.text) else 1
    if args.cmd == "usage":
        print(usage.report(cfg, providers.get(cfg), Secrets.load(cfg.secrets_dir), args.n))
        print("\nCoding sessions by size (what the prioritizer is shown):\n")
        runs = accounting.load(cfg.state_dir)
        print(accounting.actuals_table(runs))
        print("\nSessions by kind (time, tokens, context):\n")
        print(accounting.kinds_table(runs))
        return 0
    handlers = {"check": cmd_check, "login": cmd_login, "prepare": cmd_prepare,
                "sandbox": cmd_sandbox, "show-prompt": cmd_show_prompt}
    return handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
