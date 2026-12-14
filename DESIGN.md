# Gadget factory: design

A small software factory: scheduled AI agents that maintain the Middle-earth
service repositories, with one maintainer reviewing and merging their work.
This document covers how it fits together and, above all, how it is kept
in bounds. README.md covers running it.

## Principles

1. **Guardrails are automation, not prompts.** What an agent can't do is
   decided by where it runs and what it's given: a VM it can't leave, a
   container with no host access, only the secrets its role needs, and
   GitHub rules its token can't bypass. Prompts explain the rules; they are
   never the only thing enforcing them.
2. **State lives in GitHub.** Each service's issues, PRs and commits are
   its state. The factory's own state is its issues, PRs and the kanban
   board, which holds the work queue. The controller keeps only logs and
   caches locally.
3. **One switch.** The factory is one container on the host. Started, it
   runs on its schedule; stopped, nothing of it runs.
4. **One agent at a time**, started by a schedule.
5. **The maintainer decides merges and deployments.** That policy is written
   in exactly one place, `config/autonomy.toml`.
6. **Replaceable parts.** The AI runtime (Claude Code today) is behind a
   provider interface; secrets are plain files in a directory; agent types
   are a list.
7. **Readable by Python people.** Python for logic, bash only to bootstrap,
   and heavy comments in everything else (Containerfiles, cloud-init, Apache).

## The pieces

```
 host (production VM: gadget)
 ┌───────────────────────────────────────────────────────────────────────┐
 │ /root/middle-earth-gadget-secrets  (plaintext, root-only)             │
 │ /usr/local/opt/gadget-factory      (logs, board state, image, scratch)│
 │                                                                       │
 │  controller container "gadget-factory"  (deploy/factory.sh start|stop)│
 │  ┌─────────────────────────────────────────────────────────────────┐  │
 │  │ factoryctl scheduler ── at scheduled times ──► cycle.run()      │  │
 │  │                                                                 │  │
 │  │  work session (nightly):                                        │  │
 │  │  1. preflight: secrets, GitHub token, AI login, disk            │  │
 │  │  2. prioritizer ──► agent container (podman inside podman)      │  │
 │  │       claude + gh, clones of all repos; writes board.json       │  │
 │  │  3. for each card in Ready, top first (one at a time):          │  │
 │  │       coder ──► the repo's workspace (`workspace` in config):   │  │
 │  │         service repo: sandbox VM (qemu-kvm, Rocky 10, throwaway │  │
 │  │           disk), claude + gh as root on a stand-in for its host │  │
 │  │         factory repo: agent container, code and offline tests   │  │
 │  │  4. prioritizer again: re-rank after the night's work           │  │
 │  │  5. summary ──► a comment on each item worked, Slack            │  │
 │  │  daily login check: preflight only; Slack if it needs fixing    │  │
 │  └─────────────────────────────────────────────────────────────────┘  │
 └───────────────────────────────────────────────────────────────────────┘
                 │ GitHub (issues, PRs, branches)    │ Slack (webhook)
```

| Piece | Where | What it does |
|---|---|---|
| Controller | `factory/`, `images/controller/` | Scheduler, runs, preflight, starting agents, the kanban board, notifications |
| Agent runtime | `factory/providers/`, `images/agent/` | How an AI agent is logged in, configured and launched |
| Agent types | `factory/agents.py`, `prompts/` | Roles: `prioritizer` (container), `coder` (the repo's workspace: a sandbox VM, faithful or generic, or a container; `prompts/workspaces/`) |
| Sandbox VMs | `factory/sandbox/`, `templates/sandbox/` | Throwaway stand-ins for production hosts |
| Secrets | `factory/secrets.py`, SECRETS.md | Plaintext files on the host; in memory everywhere else |
| Policy | `config/autonomy.toml` | What agents may decide: merging, deploying |
| Config | `config/factory.toml` | Schedule, budgets, repos, VM sizes, versions |

### The controller container

`deploy/factory.sh` builds and runs one privileged container. It holds
the controller code, prompts and config, baked into the image at build
time. Everything an agent runs in is a child of it: agent containers run
in a podman *inside* this container, with images on a named volume, and
sandbox VMs are qemu processes it starts. So `deploy/factory.sh stop`
really stops everything.

Because the code is baked in, an agent can't change the running factory.
Its PRs to this repo take effect only when the maintainer merges, pulls,
rebuilds and restarts (README, "Changing the factory").

### Runs

`factory/cycle.py`. The scheduler starts each kind of run at its own times
(`[schedule]` in `config/factory.toml`); `factoryctl run-now` starts one by
hand. A lock file keeps it to one run at a time, and inside a run
everything is sequential, so only one agent is ever running.

A **work session** (nightly):

1. **Preflight.** Every secret the run needs is present; the GitHub token
   works; the Claude login works (a one-line session in an agent
   container); there is enough free disk. If not, Slack gets a message
   saying what is wrong and exactly how to fix it, and the run stops.
   It also checks that every repo coding agents work on has a ruleset on
   its default branch (no deletion, no force-push, PRs only) that the
   token's user can't bypass. A repo without one is reported the same way
   and skipped by coding sessions; the run goes on without it.
2. **Prioritize (opening).** The controller syncs the kanban board (see
   below) and notes the maintainer's moves on it. The prioritization agent
   reads every repo's issues and PRs (the controller's comments on them
   are the record of earlier sessions) and the board. It ranks and costs
   the work and writes `board.json`; the controller applies it, so the
   board's Ready column, top first, is the work queue.
3. **Code.** Before each session the controller reads Ready again and
   takes the top card it hasn't tried this run, so a card the maintainer
   drags to the top mid-run is worked next. For each: a fresh workspace for that repo
   (a sandbox VM for a service repo, faithful or generic; a container for
   the factory's own; none for a `none` repo, whose entries are skipped),
   one coding agent told to work on **that item only**. Its card moves to
   In progress for the session and then on by its result (see "The kanban
   board"), and the controller comments the result on the item. After a session on
   the factory repo, the controller checks the PRs it touched against
   `[policy]` in `config/autonomy.toml` (see "Guardrails"). Stop after
   `max_coding_sessions`, when time runs short (time is kept back for
   step 4), when the plan has no room for another session (see "Plan
   usage"), or when a session reports `blocked` (an environment problem
   that would hit the next one too).
4. **Prioritize (closing).** The prioritizer runs again, told what each
   coding session did and where its card went, and re-ranks. This is the
   board the maintainer sees during the day, so it's also when the
   prioritizer raises priority calls the night's work made necessary. The
   maintainer's moves and answers then shape the next session's opening pass.
5. **Summarize.** One line per session, the run's totals and the plan
   usage it took, posted to Slack (each item worked already has its
   comment, which says what its session took). The run's line goes to
   `usage.jsonl` (see "Run accounting").

Two other kinds of run: **prioritize** (the prioritizer alone; none
scheduled yet) and the daily **login check** (the preflight alone, posting
to Slack only if something needs fixing, so a dead login turns up in the
morning rather than at 1 AM).

Every agent ends with a `FACTORY_RESULT: worked | nothing-to-do |
needs-input | blocked` line, which the controller reads.

### Plan usage

`factory/usage.py`, ported from gadget-monitor's `nightly/usage.py`
(factory issue #4). The factory shares the Claude plan's limits (a rolling
5-hour window and a week) with the maintainer's own use. Before and after
every agent session the controller reads how much of each is used (the
numbers `/usage` shows in Claude Code; the provider's `plan_usage()`, from
the endpoint Claude Code calls, with the factory's login) and appends the
session to `plan-usage.jsonl` in the state directory.

A session starts only if, for both the window and the week, the usage now
plus the most a recent session of its kind used (the last 14; a guess
until there are any) plus a buffer stays within 100%. A coding session in
a work session also needs room for the closing prioritizer pass. The
buffers are `[usage]` in `config/factory.toml`; the week's is larger
because running out of the week locks the maintainer out for days. When
there's no room, coding stops (a prioritizer pass is skipped), and the run
summary says why. The endpoint isn't documented: with no reading the gate
stays shut and Slack says so (once, then daily); `[usage] gate = false`
runs without it, still recording what it can. `factoryctl usage` shows the
usage now and recent sessions'.

### Run accounting

`factory/accounting.py` (factory issue #34). The prioritizer sizes the
work; this records what it then took, so the two can be compared. For
every agent session the controller notes the item, the size its card had
when the session started, the result, wall-clock minutes (a sandbox VM's
boot included), turns, the cost Claude Code reports (its list-price
equivalent, whatever the plan), and the window and week points from "Plan
usage". Since factory issue #44 it also notes, from the transcript's
events: minutes spent waiting on the model; tokens (new input, cache
reads, cache writes, output), in all and per model; and the main
conversation's context: its size at the first model call (roughly the
rendered prompt plus Claude Code's own), its peak, the model's limit, and
how many times Claude Code compacted it to fit. Subagents' calls count
toward tokens but not the context, which they don't share. At the end of every run that ran a session (aborted and crashed
ones too), one line goes to `usage.jsonl` in the state directory: the
sessions, and the run's totals, including how much of its time limit and
of the 5-hour window it used.

That shows up in three places: the run summary's `Run totals:` line; the
controller's comment on each item worked ("It took 42 min, 120 turns,
…"); and a table in the prioritizer's prompt of what the last 30 sized
coding sessions took, per size (median and range of minutes, cost and
window points, and their results), so it can calibrate its sizes against
them. `factoryctl usage` prints the same table, and one per kind of
session (each prioritizer pass, and coding sessions) of time, tokens and
context, with tokens per model: the data for deciding whether the
prioritizer passes are worth making faster or cheaper.

### The kanban board

`factory/board.py`, `factory/workqueue.py`; factory issues #31 and #32. A
GitHub project (`[github] project` in `config/factory.toml`) shows all the
work: every open issue in the configured repos. Cards are issues only: a
PR shows on its issue's card, and the prioritizer opens an issue for any PR
that has none, so the factory always works from issues. Columns
are its Status. Its Size field is the prioritizer's cost. **It is the
source of truth for what the factory works on:** coding sessions take the
cards in Ready, top first.

| Column | Who moves cards into it |
|---|---|
| Backlog | the maintainer only; the factory never moves a card into or out of it |
| Triage | the sync (new items), the prioritizer (not judged yet), the controller (a session with nothing to do) |
| Ready | the prioritizer, in rank order; the controller, after a session that needs another |
| In progress | the controller only, while a coding session works on the card |
| Blocked, Needs review | the prioritizer, and the controller after a session; they agree with the labels of the same names |
| Done | GitHub, on close or merge; the factory never sets it (the "Auto-close issue" workflow would close the issue) |

- **Sync.** The org allows one auto-add workflow, so the controller adds
  missing items itself, to Triage: every `board_sync_minutes` (no agent, no
  Claude usage; skipped while a run holds the lock) and before each
  prioritizer pass. It changes nothing else.
- **The prioritizer decides, the controller writes.** The prompt shows
  the board, with the prioritizer's note on each card from last time; the
  prioritizer writes `board.json` (each card's status, size and a one-line
  note, Ready in rank order) and the controller applies it through
  GraphQL. The agent never writes the board. The note on a Ready card is
  shown to the coding agent ("why this, why now").
- **Cards move as the work happens.** When a coding session starts, its
  card goes to In progress. When it ends, by its `FACTORY_RESULT` and the
  `Blocked` / `Needs Review` labels on the item and on open PRs that refer
  to it (`board.result_column()`):

  | Result | Card goes to |
  |---|---|
  | `worked` | Blocked if labelled so; Needs review if labelled so or it has an open PR; else Ready (more to do) |
  | `needs-input` | Blocked or Needs review, as labelled; Blocked if neither |
  | `nothing-to-do` | Blocked or Needs review, as labelled; else Triage, to be judged again |
  | `blocked`, a timeout, an idle stop, a failed sandbox | Ready, where the prioritizer re-ranks it |

  A card the maintainer moved during the session is left where they put
  it. The controller comments the result, and where the card went, on the
  item. A run that stops mid-session (a crash, a lost login) can leave a
  card in In progress; the next prioritizer pass moves it on.
- **The maintainer's moves.** Everything is written as the maintainer's
  account, so GitHub can't say who moved a card. After applying, the
  controller saves the board (`board-snapshot.json` in the state
  directory), and records its own moves around coding sessions in it.
  Before the next pass, anything different is the maintainer's: a column
  change (In progress included), a size, or a card dragged within or into
  Ready (found by comparing the order of the whole board). These
  *overrides* are kept in `board-overrides.json`, shown to the prioritizer,
  and enforced when applying: the card keeps its column and size, and a
  card placed in Ready goes back to the top, or below the same card. One
  ends when the item closes, the card is moved again, or a coding session
  works on the item. A move back to Triage is never an override: it hands
  the card back to the prioritizer to judge again (the way to say "I've
  done what this waited on"). Between passes, a drag in Ready takes effect at once:
  the controller reads Ready before every coding session.
- **The project's own workflows** are kept to adding items to Triage and
  setting Done on close and merge. "Pull request linked to issue" (which
  moves the issue to In progress) must be off: In progress means a session
  is running, and a move into it would count as the maintainer's.
- A board that can't be opened stops a work session (it holds the queue)
  and is reported, once then daily. One that fails later in the run is
  reported the same way, and the run goes on without it. `run-now --item`
  doesn't need it.

### Why a prioritization agent hands out the work

The nightly agent this replaces (gadget-monitor `nightly/`) chose its own
work with a fixed rule: feedback on its own PRs first, else the issue
where it could make the most progress. In practice that kept it busy on
whatever had feedback rather than what mattered most. Now one agent looks
across all repos and ranks everything, PR feedback included, by importance
and cost. Coding agents are handed exactly one item and told not to pick
another. When the ranking is the maintainer's call, the prioritizer asks:
a comment on the item itself, labelled Blocked, plus a Slack ping. It
still writes a best-guess ranking, so the run isn't held up. The
maintainer can also steer by moving cards on the board, which the
controller holds the prioritizer to.

### The agent runtime (and how to replace Claude)

Everything specific to Claude Code is in `factory/providers/claude_code.py`:
which secret holds the login, the settings file to write, the command line,
how to read a session's result, how to tell a rejected login from other
failures, and how a person renews the login. The provider produces a *launch
spec* (JSON). `images/agent/agent-entry.py` follows it inside the agent's
container or VM; it knows nothing about Claude. To move to another runtime
(a local model, another vendor): write a new `Provider`, install its tool in
`images/agent/install-agent-tools.sh`, and set `[agent_runtime] provider`.

Login is a copied Claude login (the maintainer's DiRAC seat), since that
is the only way DiRAC's token budget can be used. The factory has a login
of its own, made with `factoryctl login`, kept as a secret file and copied
into each agent's home. Each refresh replaces the refresh token and
invalidates the old one. So the controller copies the login back to the
secrets directory after every session, and the next session starts from
the newest. Running one agent at a time is what makes this safe. When the
login dies anyway, runs go on hold and Slack says how to log in again
(SECRETS.md has the details).

The same install script puts the same pinned Claude Code version into both
the agent container image and the sandbox base image. Changing the version
is a one-line, reviewed change in `config/factory.toml`, and both images
rebuild themselves when it changes (their names include a hash of their
inputs).

### Sandbox VMs

A coding agent works inside a VM made to stand in for its service's
production host. It can run `init.sh`, deploy with podman compose, break
things and try again, and the VM is thrown away afterwards.

- **Base image** (`factory/sandbox/base_image.py`): Rocky Linux 10
  GenericCloud (the production OS), plus what production hosts have
  installed (podman, podman-compose, Apache with mod_ssl, NFS client and
  server) and
  the agent tools. Built once (several minutes), compressed (about 2 GB),
  rebuilt automatically when its inputs change.
- **Per session** (`templates/sandbox/session-user-data.yaml`): cloud-init
  makes the VM look like the service's host (or, for a generic repo, a
  made-up one; see "Generic sandboxes"): the same hostname and FQDN
  (resolving to the VM itself), `/root/VM.set` and the service account,
  `/service/shire` (an NFS mount with root_squash, served from the VM
  itself) and `/local`, and Apache on 80/443 forwarding to
  `127.0.0.1:8080` as IT's reverse proxy does.
- **Throwaway disk.** The base image is opened with `snapshot=on`: qemu
  writes changes to a temporary file in the scratch directory and deletes
  it when it exits, even if it is killed. Disk use is the shared base
  image plus whatever the current session writes.
- **Network.** qemu user-mode networking: outbound to the internet
  (packages, image registries, GitHub, the Claude API), and inbound only
  via an SSH port on the controller's loopback. The controller container
  has its own network namespace, so the VM can't reach services listening
  on the host's loopback (Grafana, the gadget stack). It can reach the
  host's public ports like any internet client can.
- **Secrets** are piped over SSH into `/run` (a tmpfs) in the VM, never onto
  its disk or into the cloud-init seed.

The coding agent runs Claude Code directly in the VM as root, not in a
container inside the VM. A container would put a wall between the agent
and the machine it's supposed to be testing (`init.sh` has to run on the
host). The VM is the boundary instead, and it gets the same tools at the
same versions as the agent container, from the same install script.

#### How close the sandbox is to production

| | Production | Sandbox |
|---|---|---|
| OS | Rocky Linux 10 | same (GenericCloud image) |
| Hostname, FQDN, `/root/VM.set`, service account | IT-provisioned | same values (from `config/factory.toml`) |
| podman, podman-compose | installed | installed |
| Reverse proxy | Apache, Let's Encrypt cert (mod_md), PACS `ssl.conf` | Apache, self-signed cert, the same `ssl.conf` |
| SELinux, timezone | permissive, America/Los_Angeles | same |
| Repo checkout | `/root/<repo>` | same |
| `/service/shire` | NFS share, root_squash, real secrets | NFS mount, root_squash, served by the VM itself over loopback; empty: agent makes stand-in secrets as the service account |
| Other hosts (NFS server, monitoring targets, other VMs) | reachable | not reachable as from production |
| Inbound internet traffic, real TLS | yes | no |
| GPUs, Globus, host certificates | per service | none: those repos are `generic` or `none` (below) |

The gadget monitor, service example and ZTF archive can be built, deployed
and exercised end to end this way. Some parts (gadget-monitor's SSH checks
of other hosts, real backups to NFS) can't be, and agents are told to say
so in their PRs.

#### Generic sandboxes

For a repo whose host the sandbox can't stand in for yet (factory issue
#12), `workspace = "generic"` still lets coding agents work on it, in the
same VM with a made-up identity (`<name>.sandbox.test`, `astro-<name>`,
unless the config gives values) and a per-repo `not_faithful` list of what
the VM lacks (no data partition, no NFS, no GPU, no other hosts, ...).

- The coder's "Where you are" section (`prompts/workspaces/generic.md`)
  includes that list and requires a **Not tested here** part in the PR:
  each untested part, why, and what to check on the real host after
  deploying. Review is the safeguard for those parts.
- The prioritizer sees the list in its table of repos, queues the repo's
  items like any other, costs them knowing verification is weaker, and
  leaves out items that only make sense with what the VM lacks.

Postgres, GPU and DTN are generic, and so is service-example, which
has no production host at all (factory issue #39): its `not_faithful`
line says so, and that the sandbox is the only place it runs. Where a repo's scripts key on the
host's short name or check the service account's ids, the config gives
those (postgres as `mpg`; DTN as `rohan1`, the host its `deploy.sh` runs
both the proxy and Globus on, with its real `astro-dtn` ids); the FQDN
stays made up. LSDB stays `none` until there is a token for
lincc-frameworks (factory issue #9); making a repo generic is a config
change: `workspace = "generic"` and its `not_faithful` list, read from
that repo's `init.sh`, `DEPLOY.md` and `SECRETS.md`.

## Guardrails

| Rule | Enforced by (automation) | Also stated in |
|---|---|---|
| Agents don't push to `main` | Repository rulesets: every change to `main` goes through a PR (for everyone), no force-push, no deletion. The token has no Administration permission, so it can't change them. The preflight checks each workable repo has them, and coding agents skip a repo that doesn't | prompts, from `config/autonomy.toml` |
| Agents don't merge or approve PRs | Two layers, both generated from `config/autonomy.toml`: Claude Code deny rules (`gh pr merge`, ...) and a guard hook run before every shell command that refuses merges by any obvious route (`gh pr merge`, REST `/pulls/N/merge`, GraphQL `mergePullRequest`, auto-merge, `gh pr review --approve`). Not airtight: see "Known gaps" | prompts, and the guard's refusal message |
| Agents don't deploy to production | No agent has a route or credentials to a production host: coders are in a VM; the prioritizer is in a container with only GitHub/Slack/AI tokens; no host SSH keys exist in either | prompts, from `config/autonomy.toml` |
| Coding happens in a sandbox | The controller only starts coding agents inside a fresh workspace (a VM, or for the factory repo a container), launched by code, with the agent started inside it | `prompts/workspaces/` |
| Sandboxes are ephemeral | `snapshot=on` disk; VM killed and session files removed at session end; everything is a child of the controller container | |
| One agent at a time | Run lock; sessions run sequentially | |
| Bounded cost | Per-session time limits and max turns; per-run time and session limits; schedule | |
| Bounded disk | Preflight refuses to start under 15 GB free; one shared base image; VM writes deleted on exit; logs pruned after 60 days | |
| Least-privilege secrets | Each agent type lists the secrets it gets; only those reach its tmpfs | |
| Secrets stay in memory | Read at run start; staged on tmpfs (`/dev/shm` in the controller, `/run` in VMs); removed after each session. The one exception: a refreshed Claude login is written back to the secrets directory | |
| Factory changes are reviewed | The running factory is a built image of the repo; agents can only open PRs, and nothing reaches the running factory until the maintainer merges, rebuilds and restarts | `prompts/workspaces/container.md` |
| Agents don't change their own policy | Coding agents work on the factory repo, which holds `config/autonomy.toml` and the code enforcing it. Deny rules stop their editing tools from changing that file; after every factory session the controller checks the PRs it touched: one that changes `protected_paths` gets a comment, the Blocked label and a Slack message, one that changes `flag_paths` (the enforcing code) a "Touches guardrails" comment. All in `[policy]` in `config/autonomy.toml` | prompts, from `config/autonomy.toml` |

What the maintainer must set up for these to hold: a ruleset on every
repo's `main` (README, "Protecting a repository"; done for all
dirac-institute repos), and a fine-grained token without Administration
permission (done).

Known gaps (each is an issue in the factory repo):

- **Merging is blocked on the agent's side only.** Agents act as the
  maintainer's GitHub account, so GitHub can't tell their merge from the
  maintainer's, and the ruleset can't require an approval (nobody can
  approve their own PR). The deny rules and guard stop the obvious routes
  and remind the agent of the policy; an agent set on getting around them
  (say, by writing its own HTTP client) could. A separate GitHub identity
  for agents fixes this properly, and is long-term backlog. It's also
  where a future agent type that may review or merge would fit.
- The agent can read its own tokens (they're in its environment), so a
  misbehaving agent could misuse them within their permissions. Short-lived,
  narrower tokens (a GitHub App) would shrink that.
- Sandbox VMs have unrestricted outbound internet.
- All agents post as the maintainer's GitHub account, told apart only by a
  `🤖` marker line.
- Slack is one-way: the maintainer answers on GitHub.
- The plan-usage gate sizes a session by the most a recent one used; it
  isn't sampled during a session, so one session much larger than usual
  can still run the window out.

## Changing the factory

The prioritization agent may open small PRs against this repo (prompts,
config, docs, small fixes); bigger changes become issues. The maintainer
merges, then on the host:

```bash
cd /root/gadget-factory && git pull
deploy/factory.sh build && deploy/factory.sh restart
```

To add an agent type: an entry in `AGENT_TYPES` (`factory/agents.py`), a
prompt in `prompts/`, an `[agents.<name>]` section in the config, and a
call from `factory/cycle.py`.

## Choices and alternatives

- **qemu directly, not libvirt.** One process per VM, started and killed by
  the controller, inside the controller container. libvirt would add a
  daemon on the host, and VMs that outlive the container.
- **`claude -p` (headless) rather than background sessions.** Each session
  is a subprocess with a time limit and a JSON transcript. The nightly
  agent's `claude --bg` sessions needed idle polling and one-time interactive
  setup; here the controller only watches the transcript grow, and stops a
  session that goes quiet. The cost: you can't attach to a running session. You can follow
  the transcript, and use `factoryctl sandbox` to poke at a VM yourself.
- **Podman inside the controller container**, rather than giving it the
  host's podman socket, so agent containers can't outlive it and the host's
  own containers (the gadget stack) are out of the controller's reach.
- **The work queue as the Ready column of a GitHub project**, so the
  maintainer sees all the work in one place, where the rest of it lives,
  and steers by dragging cards. (It began as markdown in an issue, which
  could be read and argued with but not steered directly.)
