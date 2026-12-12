# middle-earth-gadget-factory

A software factory for maintaining and adding features to the Middle-earth VM
infrastructure: scheduled AI agents that prioritize the work across the
service repositories and the factory itself, then make and test changes
(in throwaway sandbox VMs for the services, in a container for the factory)
and open pull requests for the maintainer to review, merge and deploy.

- **DESIGN.md**: how it fits together, and the guardrails.
- **SECRETS.md**: the secrets it needs and how they're handled.
- **Deferred work**: issues in the factory repo, which the prioritizer reads.
- `service-repositories/`: the service repos, as git submodules, for reference.

## Layout

| Path | What |
|---|---|
| `deploy/factory.sh` | Build, start, stop the factory container (the on/off switch) |
| `config/factory.toml` | Schedule, budgets, repos, sandbox sizes, versions |
| `config/autonomy.toml` | What agents may decide (merging, deploying): the only place it's written |
| `prompts/` | Agent prompts: `common.md` plus one per agent type |
| `factory/` | The controller (Python): `cycle.py` is a run, `agents.py` the agent types |
| `factory/providers/` | The AI runtime (Claude Code) behind a replaceable interface |
| `factory/sandbox/` | Sandbox VMs: base image, cloud-init seed, qemu |
| `templates/sandbox/` | cloud-init and Apache templates for sandbox VMs |
| `images/controller/` | The controller container image |
| `images/agent/` | The agent container image, its install script (shared with the VM base image) and `agent-entry.py` |
| `bin/factoryctl` | The command line (inside the container) |
| `tests/` | Offline tests: `python3 -m unittest discover -s tests` |
| `.github/workflows/checks.yml` | CI: the offline tests, shellcheck and py_compile on every PR and push to main |

## Running it

On the host, as root, from this checkout:

```bash
deploy/factory.sh build       # build the controller image from the committed tree
deploy/factory.sh start       # factory on: runs at the times in config/factory.toml
deploy/factory.sh stop        # factory off, including any agent or VM in progress
deploy/factory.sh status
deploy/factory.sh logs        # the scheduler's log
```

Commands inside the container go through `deploy/factory.sh ctl ...`:

```bash
deploy/factory.sh ctl check                 # secrets, GitHub, AI login, disk
deploy/factory.sh ctl login                 # log the factory in to Claude again (SECRETS.md)
deploy/factory.sh ctl prepare               # build the agent image and the sandbox base image now
deploy/factory.sh ctl run-now               # a work session now
deploy/factory.sh ctl run-now --prioritize-only
deploy/factory.sh ctl run-now --item dirac-institute/middle-earth-ztf#12
deploy/factory.sh ctl sandbox --repo middle-earth-service-example   # a VM to look around in
deploy/factory.sh ctl notify "hello"        # test Slack (the bot if set up, else the webhook)
deploy/factory.sh ctl usage                 # Claude plan usage now, and per recent session
deploy/factory.sh ctl show-prompt coder     # see what an agent is told
```

Each run's files are in `/usr/local/opt/gadget-factory/runs/<date_time>/`:
`run.log` (the controller's account of the run, including each agent's
final summary), `prioritizer-opening.jsonl`, `coder-N.jsonl` and
`prioritizer-closing.jsonl` (full agent
transcripts, one JSON event per line), `coder-N.console.log` (the VM's
console) and `prioritizer-*/out/board.json` (the board the prioritizer
asked for; what the controller did with it is in `run.log`). Runs are
kept 60 days. `plan-usage.jsonl` in the state directory has the Claude plan
usage before and after every agent session, kept indefinitely (DESIGN.md,
"Plan usage").

The kanban board is [project 7](https://github.com/orgs/dirac-institute/projects/7)
(DESIGN.md, "The kanban board"). It is the work queue: coding sessions take
the cards in Ready, top first. Drag cards to steer the factory: a card
dragged to the top of Ready is worked next, and the factory keeps your
moves. Each item worked gets a comment from the controller with the
session's result. The scheduler's log shows the board syncs; the state
directory holds `board-snapshot.json` (the board as the factory last left
it), `board-overrides.json` (your moves it is holding to) and
`board-notes.json` (the prioritizer's notes on the cards). Deleting the
first two makes the next pass start fresh, with no overrides.

### From Slack

With the Slack app's tokens in the secrets directory (SECRETS.md) and your
Slack member ID in `[slack] allowed_users`, mention the bot in
#gadget-factory, DM it, or use `/factory` (if the app has that slash
command): `status` (what's running and queued, the top of Ready, the last
run), `prioritize` (a prioritizer pass, run as soon as no other run is
going), `stop` (the run going now stops after its current agent session)
or `help`. Anyone else is refused. The scheduler's log says whether the
bot connected. The state directory's `current-run.json`, `last-run.json`
and `stop-requested` are what `status` and `stop` use.

Follow a session while it runs:

```bash
tail -f /usr/local/opt/gadget-factory/runs/*/coder-1.jsonl
```

## Changing the factory

Agents (and people) change it by PR. After merging:

```bash
git pull && deploy/factory.sh build && deploy/factory.sh restart
```

`build` refuses to run with uncommitted changes, so the running factory
is always a commit you can look up (`deploy/factory.sh status` shows which).

## First bring-up

None of the container or VM parts have been run yet. The code was written
on the production host without changing it. Bring it up in this order,
watching each step:

1. **Secrets.** `/root/middle-earth-gadget-secrets` exists with
   `github-token` (done). Add `slack-webhook-url`, and the Slack app's
   `slack-bot-token` and `slack-app-token` (SECRETS.md). The Claude
   login comes in step 5.
2. **GitHub.** Done: the factory repo and its kanban board (project 7, set
   in `[github] project`) exist, and every dirac-institute repo has the `main`
   ruleset (see "Protecting a repository"). Push this repo there.
3. **Config.** Check `config/factory.toml`, especially the sandbox
   hostnames and service accounts for service-example and ZTF (made up
   for now: copy the real `/root/VM.set` values if those VMs exist).
4. `deploy/factory.sh build`, then start it with the schedule out of the way
   (or just don't wait for 01:00), and `deploy/factory.sh ctl prepare`. Things to
   watch, untested so far:
   - podman inside the controller container builds the agent image
     (`images/controller/containers.conf` has the usual podman-in-podman
     settings);
   - the Claude Code installer accepts the pinned version;
   - the base image build: download, boot, SSH, package install, power-off.
5. `deploy/factory.sh ctl login` (SECRETS.md): log the factory in, which
   ends with the same check as `deploy/factory.sh ctl check`. Unverified:
   that `claude auth login` works headless in the container (URL and pasted
   code), whether the DiRAC seat needs `--sso`, that the login file alone
   is enough (no other state from `~/.claude.json`), that `.claude.json`
   skips every first-run prompt, and whether a second login of the same
   account logs out your own Claude sessions.
6. `deploy/factory.sh ctl sandbox --repo middle-earth-service-example`, then
   SSH in (the command is printed) and run that repo's `init.sh` and
   `podman compose up -d --build` by hand; check `curl -k https://<fqdn>/`.
   Watch memory: the VM takes 4 GB on a 15 GB host that also runs the
   gadget stack.
7. `deploy/factory.sh ctl run-now --prioritize-only`, and look at the board.
8. `deploy/factory.sh ctl run-now --item <a small issue>`, and read the PR.
9. Then leave it on the schedule, and turn off the gadget-monitor nightly
   cron job, which this replaces.

## Protecting a repository

Every repository the factory's token can write to must protect its default
branch, so no change reaches `main` except through a pull request. All the
dirac-institute repos have this. Do it for any repo before adding it to the
token (the lincc-frameworks ones, when their token comes):

1. The repo must be public (GitHub's free plan has no rulesets for private
   repos).
2. Settings → Rules → Rulesets → New ruleset → Import a ruleset, and pick
   `deploy/github-ruleset-main.json`: target the default branch, active;
   no deletion, no force-push, changes only by pull request.
3. Check it from the factory's token: `GET /repos/OWNER/REPO/rules/branches/main`
   should list `deletion`, `non_fast_forward` and `pull_request`.
   The factory checks this itself before every run (`factoryctl check`
   too): coding agents skip a repo without these rules, and Slack says so.

The ruleset requires no approvals, because agents currently act as the
maintainer's own account and nobody can approve their own PR. So it stops
agents pushing to `main` but not merging a PR; the factory blocks merging
on the agent's side instead (DESIGN.md, "Guardrails").
