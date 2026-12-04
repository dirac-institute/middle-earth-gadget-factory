"""factoryctl: the factory's command line. Run it as bin/factoryctl.

In the controller container (podman exec -it gadget-factory factoryctl ...):

    factoryctl scheduler                the container's main process: scheduled runs
    factoryctl run-now                  one full run now (waits for nothing; refuses
                                        if a run is already going)
    factoryctl run-now --prioritize-only
    factoryctl run-now --item owner/repo#N
                                        skip prioritization; one coding session on N
    factoryctl check                    preflight only: secrets, GitHub, AI login, disk
    factoryctl prepare                  build the agent image and the sandbox base image
    factoryctl sandbox --repo NAME      boot a sandbox VM for a repo and hold it, to
                                        look around by hand (Ctrl-C ends it)
    factoryctl notify "text"            send a Slack message (tests the webhook)
    factoryctl show-prompt AGENT        print an agent's prompt with sample values
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from . import agents, config, containers, cycle, notify, prompts, providers, scheduler
from .sandbox import base_image
from .secrets import Secrets


def cmd_check(cfg, args) -> int:
    run_dir = cfg.state("runs", "manual-check")
    ctx = agents.RunContext(cfg=cfg, secrets=Secrets.load(cfg.secrets_dir),
                            provider=providers.get(cfg), run_dir=run_dir,
                            deadline=time.monotonic() + 3600)
    try:
        cycle.preflight(ctx)
    except cycle.RunAborted as e:
        print(f"check FAILED: {e}")
        return 1
    print("check ok")
    return 0


def cmd_prepare(cfg, args) -> int:
    print("agent image:", containers.ensure_agent_image(cfg))
    print("sandbox base image:", base_image.ensure(cfg))
    return 0


def cmd_sandbox(cfg, args) -> int:
    repo = next((r for r in cfg.repos if r.name == args.repo), None)
    if repo is None or not repo.sandbox:
        print(f"no sandbox-enabled repo named {args.repo!r}")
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


def cmd_show_prompt(cfg, args) -> int:
    samples = {
        "prioritizer": dict(REPOS_TABLE="| owner/repo | yes |", FACTORY_REPO=cfg.factory_repo,
                            QUEUE_ISSUE=cfg.queue_issue or "(none)", PREVIOUS_QUEUE="(none)",
                            OUTPUT_FILE="/run/factory/out/queue.md", MAX_SESSIONS="3",
                            MAX_ITEMS="6"),
        "coder": dict(REPO="owner/repo", REPO_NAME="repo", FQDN="host.example.edu",
                      ITEM_REF="owner/repo#1", ITEM_NUMBER="1", ITEM_KIND="issue",
                      ITEM_TITLE="Example", ITEM_URL="https://github.com/owner/repo/issues/1",
                      ITEM_NOTE="example"),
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
    sub.add_parser("prepare")
    p = sub.add_parser("sandbox")
    p.add_argument("--repo", required=True)
    p = sub.add_parser("notify")
    p.add_argument("text")
    p = sub.add_parser("show-prompt")
    p.add_argument("agent", choices=sorted(agents.AGENT_TYPES))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()

    if args.cmd == "scheduler":
        scheduler.main(cfg)
        return 0
    if args.cmd == "run-now":
        return 0 if cycle.run(cfg, item=args.item, prioritize_only=args.prioritize_only) else 1
    if args.cmd == "notify":
        return 0 if notify.post(Secrets.load(cfg.secrets_dir), args.text) else 1
    handlers = {"check": cmd_check, "prepare": cmd_prepare, "sandbox": cmd_sandbox,
                "show-prompt": cmd_show_prompt}
    return handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
