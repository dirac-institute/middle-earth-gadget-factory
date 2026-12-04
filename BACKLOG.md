# Backlog

Deferred work, one entry per future GitHub issue in the factory repo. When
the repo is on GitHub, each `##` section becomes an issue (title = heading,
body = text) and is deleted from here. Until then, add new entries at the
end, in the same form.

## Verify the untested parts on first bring-up

Nothing that needs podman, qemu or the network has been run yet (README,
"First bring-up"). Expect fixes in: podman-in-podman settings, the base
image build (package names, cloud-init clean, power-off), `.claude.json`
first-run flags, and `factoryctl login` (`claude auth login` in a
container; whether the DiRAC seat needs `--sso`).

## Ruleset check in preflight

The no-merge guardrail depends on every repo's `main` having a ruleset
that requires a PR. Have preflight check this through the API (rulesets
are readable with Metadata: read) and refuse to work on a repo without one.

## Plan-usage budget

Port the gadget-monitor nightly agent's `usage.py`: snapshot plan usage
before and after each session, and only start another session if the
5-hour window and the week have room. The factory's copied login is the
same kind usage.py used, so its access token should work for the usage
endpoint. Related: "Running during the day".

## Two-way Slack: talk to the prioritizer

The prioritizer can ping the maintainer but answers have to go on GitHub,
and it only runs on schedule. Add a Slack daemon (a Slack app with a bot
token, Socket Mode, running in the controller container) through which
the maintainer can talk to the prioritizer and start a prioritizer session
whenever they like: answer its questions in a thread, ask it to re-rank,
ask why something is where it is. Replies also go to the queue issue (or
board), so GitHub stays the record. It must take the run lock like any
other run, and its sessions count toward the token budget.

The Slack app exists and is approved with this in mind: "Gadget factory",
app `A0CQHHZ2ZLG` in workspace `T7MJ2UW9Y`, posting to #gadget-factory.
Socket Mode, interactivity and these are already granted, so the daemon
needs no new approval:

- bot scopes: `incoming-webhook`, `chat:write`, `app_mentions:read`,
  `channels:history`, `groups:history`, `im:history`, `reactions:read`,
  `reactions:write`, `commands`;
- bot events: `app_mention`, `message.groups`, `message.channels`,
  `message.im`, `reaction_added`.

It will need the bot token (`xoxb-…`) and the app-level Socket Mode token
(`xapp-…`) as secrets (`slack-bot-token`, `slack-app-token`). Use the
`slack_bolt` Python package in Socket Mode; posting through the bot
(`chat:write`) instead of the webhook lets replies thread under the
factory's questions.

## Running during the day, alongside the maintainer

Work sessions run overnight only, because the factory spends the
maintainer's own Claude usage, and daytime runs would compete with the
maintainer's interactive work. Running during the day as well (more
throughput, and quicker turnaround on review feedback) needs a usage
budget first (see "Plan-usage budget"): run only when the 5-hour window and
the week have room to spare, and back off when the maintainer is using
Claude. Also decide how sessions and daytime prioritizer runs interleave
(`[schedule]` already has separate lists per kind of run).

## A GitHub identity for the factory (long term)

Agents post as the maintainer, told apart only by a `🤖` line. That's also
why merging is blocked only on the agent's side (deny rules and the guard
hook, DESIGN.md "Guardrails"): GitHub can't tell an agent's merge from the
maintainer's, and the ruleset can't require approval. A GitHub App (or bot
account) would make authorship plain, let `main` require an approval the
agent can't give itself, and give short-lived (1 hour), per-repo
installation tokens instead of one long-lived token in every agent's
environment. Organizationally awkward, so deferred until the factory has
proven itself.

## An agent type that may review or merge (later, unspecified)

The maintainer may later want an agent that reviews and merges PRs. Not
specified yet: wait to see how the rest of the factory performs. When it
comes, the merge policy in `config/autonomy.toml` will need to be per agent
type rather than global (an `agents` list per section, say), and it should
wait for the GitHub identity above, so that GitHub, not just the guard,
decides who may merge.

## Tokens for more than one GitHub owner

A fine-grained token covers one owner (`dirac-institute`), so the
`lincc-frameworks` repos (lsdb, gpu) can be read but not written. Support
`github-token-<owner>` secrets and pick by repo owner (the coder needs one;
the prioritizer may need several, which `gh` can't hold at once).

Before any lincc-frameworks repo gets a writable token, import
`deploy/github-ruleset-main.json` into it (README, "Protecting a
repository"), as was done for every dirac-institute repo, and check it with
the factory's token. Rulesets need the repo to be public (or a paid plan).

## Restrict sandbox VM egress

Sandbox VMs can reach the whole internet. Allow only what's needed
(GitHub, the Anthropic API, Rocky/EPEL mirrors, container registries,
PyPI), for example with nftables in the controller's network namespace or
passt's filtering.

## Closer production stand-in: NFS with root_squash

`/service/shire` in the sandbox is a local directory. Production's is an
NFS share with root_squash, which is exactly where init.sh bugs hide (root
can't read the service account's files). Run an NFS server inside the VM
exporting a local directory with root_squash, and mount it at
`/service/shire`.

## Sandboxes for the remaining repos

- `middle-earth-postgres`, `middle-earth-lsdb`: probably workable with
  stub storage mounts; try them and switch `sandbox = true`.
- `middle-earth-gpu`: no GPU in a VM here; at most a CPU-only stub.
- `idac-uw-dtn`: Globus, host certificates, several hosts.
- gadget-monitor's checks SSH to other hosts: give the sandbox stand-in
  targets (a second small VM, or containers answering SSH).

## Faster sandboxes

Each session pulls container base images and builds from scratch. Pre-pull
each repo's base images into the base image (or a per-repo layer), and
measure session start-up time.

## Agent container inside the VM

Coding agents run Claude Code natively in the VM (same install script as
the agent image). Running the agent image itself inside the VM, sharing
the VM's namespaces, would make the two environments identical.

## Other Claude login methods

The factory uses a copied Claude login (the maintainer's DiRAC seat),
written back after each session because refreshing it invalidates the old
one. That's the only way DiRAC supports for reaching its token budget
today. If that changes, a long-lived token (`claude setup-token`,
`CLAUDE_CODE_OAUTH_TOKEN`) or an API key would remove the write-back and
the one-at-a-time constraint on logins. Each is a small addition to
`factory/providers/claude_code.py`.

## Stuck sessions

Sessions are bounded by time and turns only. Detect a session that has
stopped making progress (no transcript events for N minutes) and end it
early, as the nightly agent's idle check did.

## A run history page

Runs are only visible as files and Slack lines. A small page (perhaps
served via the gadget front door) listing runs, results, transcripts and
PR links.

## CI for the factory repo

Run `python3 -m unittest discover -s tests`, `shellcheck` and
`py_compile` on every PR with GitHub Actions, so agent PRs to the factory
are checked before review.

## More agent types

- a reviewer agent that reviews coding agents' PRs before the maintainer
  does;
- a triage agent that turns monitoring alerts or Slack messages into issues.

## Retire the gadget-monitor nightly agent

Once the factory has run unattended for a while: remove the nightly cron
line, and remove `nightly/` from middle-earth-gadget-monitor (by PR).

## Real sandbox identities

`config/factory.toml` has made-up service accounts and hostnames for the
service-example and ZTF sandboxes. Replace them with the values from the
real VMs' `/root/VM.set` (and check ZTF's FQDN: it is served as ztf.uw.edu).

## Cap the state directory's size

Logs are pruned by age only. Prune by total size too, and report the state
directory's size in each run summary.

## Replace the queue issue with a kanban board

The work queue is one issue (#1) whose body the controller overwrites each
run. That's hard to steer item by item and loses history. Move to a GitHub
Projects board in `dirac-institute`, holding issues and PRs from every
service repo, with a status column per stage, e.g.:

    Triage → Ready (ranked) → In progress → In review → Waiting on maintainer → Done

- The prioritizer adds new items to Triage, sets cost and priority
  fields, and orders Ready. Coding sessions take items from the top of
  Ready, in order.
- The controller moves an item to In progress when a session starts and
  to In review / Waiting on maintainer from the session's FACTORY_RESULT.
- The maintainer steers by dragging cards: moving one to the top of Ready,
  or out of it, overrides the prioritizer, which must respect manual moves
  (record who moved what, or a "pinned" field).
- Run summaries need a new home (comments on each item worked, or a
  "Factory runs" issue).

To work out: Projects v2 is GraphQL-only (`gh project` covers some of it);
the token needs the organization "Projects: read and write" permission;
check whether a `dirac-institute` project can hold `lincc-frameworks`
issues. Code to change: `workqueue.py` (read the board instead of parsing
markdown), the publishing and summary steps in `cycle.py`, and
`prompts/prioritizer.md`.
