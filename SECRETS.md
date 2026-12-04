# Secrets

Secrets are never in this repository. They live on the host in one
directory, one plaintext file per secret:

    /root/middle-earth-gadget-secrets/      (mode 700, owned by root)
        github-token                        (each file mode 600)
        claude-oauth-token
        slack-webhook-url

Plaintext on purpose: whoever has root on the host can read, check or
replace any of them with `cat` and an editor, with no tool to learn. Change the
location with `FACTORY_SECRETS=/elsewhere deploy/factory.sh start`.

## How they reach agents

1. `deploy/factory.sh` mounts the directory read-only into the controller
   container at `/secrets`.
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
4. `agent-entry.py` reads them into the agent's environment variables.

## The secrets

### `github-token`

A fine-grained personal access token. On GitHub: Settings → Developer
settings → Fine-grained tokens → Generate.

- Resource owner: `dirac-institute`. A fine-grained token covers one owner,
  so the `lincc-frameworks` repos are read-only to the factory for now
  (BACKLOG.md).
- Repository access: the service repos and the factory repo.
- Permissions: Contents, Issues, Pull requests, Workflows: read and write;
  Actions, Metadata: read. **No** Administration (that would let it
  change rulesets).
- Workflows lets agents change CI (`.github/workflows`). That's deliberate:
  the safeguard is the ruleset on `main`, which holds for people and agents
  alike, so a CI change still needs the maintainer to merge it.
- Expiry: GitHub's maximum. Preflight notices when it stops working and
  posts to Slack.

### `claude-oauth-token`

A long-lived Claude token for the factory's Claude account seat. On any
machine where `claude` is installed:

```bash
claude setup-token      # opens a browser login; prints a token starting sk-ant-oat
```

Write the token to the file (one line). It lasts about a year. The
controller warns on Slack 30 days before (it counts from the file's
modification time, so write a new file rather than editing in place when
you renew). If the login is rejected, the run stops and Slack says to
redo this.

Instead, `anthropic-api-key` (an Anthropic API key, billed per token) also
works; it's used only if `claude-oauth-token` is absent.

### `slack-webhook-url`

A Slack incoming webhook URL (a Slack app with "Incoming Webhooks" turned
on, pointed at the channel or DM where the factory should talk to you).
Optional: without it, notifications only go to the logs. The
prioritization agent gets it too, to ask you about priorities.

## Setting up the directory

```bash
install -d -m 700 /root/middle-earth-gadget-secrets
cd /root/middle-earth-gadget-secrets
# For each secret: write the value, then lock the file down.
vi github-token && chmod 600 github-token
```
