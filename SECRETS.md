# Secrets

Secrets are never in this repository. They live on the host in one
directory, one plaintext file per secret:

    /root/middle-earth-gadget-secrets/      (mode 700, owned by root)
        github-token                        (each file mode 600)
        claude-credentials.json
        slack-webhook-url
        slack-bot-token
        slack-app-token

Plaintext on purpose: whoever has root on the host can read, check or
replace any of them with `cat` and an editor, with no tool to learn. Change the
location with `FACTORY_SECRETS=/elsewhere deploy/factory.sh start`.

## How they reach agents

1. `deploy/factory.sh` mounts the directory into the controller container
   at `/secrets`. It's writable only so the controller can save the
   refreshed Claude login (below); agents never see the directory itself.
2. At the start of each run the controller reads the files into memory
   (`factory/secrets.py`). A replaced file is picked up by the next run;
   nothing needs restarting.
3. Each agent type lists the secrets it needs (`AGENT_TYPES` in
   `factory/agents.py`). Only those are written, for that session only, to:
   - a mode-700 directory on `/dev/shm` (tmpfs: memory) in the controller,
     mounted read-only into an agent container; or
   - `/run/factory-secrets` (tmpfs) in a sandbox VM, sent over SSH.

   They are removed when the session ends. They never go into an image, a
   VM disk, a cloud-init seed, a log or git.
4. `agent-entry.py` puts them where the agent's tools look for them:
   environment variables (`GH_TOKEN`), or files in the agent's home (the
   Claude login).

## The secrets

### `github-token`

A fine-grained personal access token. On GitHub: Settings → Developer
settings → Fine-grained tokens → Generate.

- Resource owner: `dirac-institute`. A fine-grained token covers one owner,
  so the `lincc-frameworks` repos are read-only to the factory for now
  (factory issue #9).
- Repository access: the service repos and the factory repo.
- Permissions: Contents, Issues, Pull requests, Workflows: read and write;
  Actions, Metadata: read. **No** Administration (that would let it
  change rulesets).
- Workflows lets agents change CI (`.github/workflows`). That's deliberate:
  the safeguard is the ruleset on `main`, which holds for people and agents
  alike, so a CI change still needs the maintainer to merge it.
- Expiry: GitHub's maximum. Preflight notices when it stops working and
  posts to Slack.

### `claude-credentials.json`

The factory's Claude login: the maintainer's Claude account (the DiRAC
seat), logged in the ordinary way, which is how DiRAC's token budget is
reached. It is what Claude Code keeps in `~/.claude/.credentials.json`: a
short-lived access token and a refresh token.

**Make it with the factory, not by copying one you already have:**

```bash
deploy/factory.sh ctl login          # or: ... ctl login --sso
```

This runs `claude auth login` in an agent container: open the URL it
prints, log in, paste the code back. It saves the login here, checks that
it works, and posts to Slack. Nothing needs restarting.

Why its own login: each time Claude Code refreshes an access token it gets
a new refresh token, and the old one stops working. Two places sharing one
login would keep logging each other out. A separate login (a separate
`claude auth login`) has its own refresh token, so the factory and your own
Claude sessions don't interfere. The same rule is why only one agent
runs at a time, and why the controller copies the file back here after
every session: the next session must start from the newest refresh token.
The previous version is kept as `.claude-credentials.json.prev`.

When it stops working (logged out, revoked, or the refresh token expired):

- the run in progress stops, and further runs are on hold;
- Slack gets one message saying so and how to fix it (the command above),
  then a reminder each day until it is fixed;
- a daily login check (`[schedule] login_check_times`, 09:00) catches it
  during the day, before the night's session;
- two weeks before the refresh token's own expiry date, Slack gets a
  warning;
- once it works again, Slack says so.

### `slack-webhook-url`

A Slack incoming webhook URL (a Slack app with "Incoming Webhooks" turned
on, pointed at the channel or DM where the factory should talk to you).
Optional: without it, notifications only go to the logs. The
prioritization agent gets it too, to ask you about priorities.

### `slack-bot-token` and `slack-app-token`

The "Gadget factory" Slack app's two tokens, for the Slack daemon (factory
issue #5): the maintainer gives the factory commands in Slack, and the
factory posts through its bot (so it can be answered in a thread) instead
of the webhook. Optional: without both, Slack commands are off and posts
go through `slack-webhook-url`.

- `slack-bot-token`: the bot token, `xoxb-...` (api.slack.com → Your Apps
  → Gadget factory → OAuth & Permissions → Bot User OAuth Token).
- `slack-app-token`: the app-level token for Socket Mode, `xapp-...`
  (Basic Information → App-Level Tokens; it needs the `connections:write`
  scope).

Only the controller uses them; no agent gets them. They are read when the
controller starts, so after adding or replacing them run
`deploy/factory.sh restart`. The bot must be a member of the channel in
`[slack] channel` (`/invite @Gadget factory` there), and commands are only
taken from the people in `[slack] allowed_users` (`config/factory.toml`).

## Setting up the directory

```bash
install -d -m 700 /root/middle-earth-gadget-secrets
cd /root/middle-earth-gadget-secrets
# For each secret: write the value, then lock the file down.
vi github-token && chmod 600 github-token
```
