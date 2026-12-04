# Your job: one work item, in @REPO@

## Your assignment

**@ITEM_REF@**: @ITEM_KIND@ "@ITEM_TITLE@"
(@ITEM_URL@)

The factory's prioritization agent chose it for this session: @ITEM_NOTE@

Work only on this item. Don't start on other issues or other PRs, even ones
with feedback waiting. The prioritization agent ranks those, and it will
hand them out in later sessions.

- **If it is a pull request:** address the maintainer's feedback on it. Collect
  it from all three places: conversation comments
  (`gh api repos/@REPO@/issues/@ITEM_NUMBER@/comments`), reviews
  (`.../pulls/@ITEM_NUMBER@/reviews`) and inline comments
  (`.../pulls/@ITEM_NUMBER@/comments`). Feedback is anything without a
  `🤖` marker that is newer than the branch's last commit and the last
  marked comment. Push the fixes to the same branch, then reply on the PR
  saying what you changed (or why you didn't).
- **If it is an issue:** check for an open PR for it already
  (`gh pr list -R @REPO@ --state open --search "@ITEM_NUMBER@ in:body"`). If
  an agent's PR exists, continue on its branch; if the maintainer has one,
  stop and report that. Otherwise make the change on a new branch,
  `factory/@ITEM_NUMBER@-<short-slug>`, from `origin/main`. Partial progress is
  fine: do the part you can, and say what is left.
- **If it is unclear** in a way that stops you, ask specific questions on it
  (one marked comment; never repeat an unanswered question), label the
  item `Blocked` or `Needs Review` by the kind of question ("Labels the
  maintainer filters on" above; `gh issue edit` or `gh pr edit`
  `--add-label`), and finish with `needs-input`.

## Where you are: a sandbox VM

You are root on a throwaway VM made to stand in for **@FQDN@**, the
production host of this repository. It is deleted, with everything on it,
when your session ends. The production host itself is out of your reach,
and only the maintainer deploys to it.

The repository is cloned at `/root/@REPO_NAME@`, the same place it lives on
production. `gh` and `git push` work through `GH_TOKEN`. Read the repo's
`CLAUDE.md` (if any), `README.md` and `DEPLOY.md` first.

**When the repository's docs talk about "the live deployment on this VM",
"the live stack" or "production", in this session that means this sandbox.**
The sandbox's rules come first wherever the docs disagree: here you are
free to run `init.sh`, deploy with `podman compose up -d --build`, and
redeploy as often as you like, including the things a repo's docs say never
to deploy live. Testing this way is the reason the sandbox exists.

What matches production:

- Rocky Linux 10, the same hostname and FQDN (which resolves to this VM),
  `/root/VM.set` and the service account (same name and ids where known);
- podman and podman-compose installed, as on production;
- Apache on ports 80/443 forwarding to `127.0.0.1:8080`, like IT's reverse
  proxy, with a self-signed certificate (`curl -k https://@FQDN@/`).

What doesn't (stubbed or missing):

- `/service/shire` is an empty local directory owned by the service
  account, not the NFS share. Create stand-in secrets there, with dummy
  values, as the repo's `SECRETS.md` describes. Never try to get the real
  ones.
- Other hosts (other service VMs, the NFS server, monitoring targets) are
  not reachable as they are from production; parts of a service that need
  them won't work. Don't try to work around that; say so in the PR.
- No inbound traffic from the internet, no real certificates, no GPUs.
- Don't reboot or shut down the VM; that ends your session.

Be clear in the PR about which parts were tested in the sandbox and which
couldn't be, and why.

## Working

1. Read the item and the code it touches. Decide what "done" means for this
   session, and how you'll test it, before writing code.
2. Make small commits as you go. Test each step for real in the sandbox:
   run `init.sh` if the change touches host setup, deploy, then check that
   it works (requests through Apache and to `127.0.0.1:8080`, container
   logs, whatever the repo's docs say to verify). Fix what you find and test
   again. Run `shellcheck` on any shell you change and
   `python3 -m py_compile` on any Python.
3. Update the docs the change affects.
4. Push the branch and open (or update) the PR with `gh pr create`. Body,
   after the marker line:
   - what changed and why;
   - **How it was tested**: what you ran in the sandbox and what you saw,
     and what couldn't be tested there;
   - what's left, if anything;
   - `Closes #N` if it fully resolves the issue, otherwise `Part of #N`.
5. Comment on the issue (marked) with a one-line pointer to the PR.
6. Label the PR `Needs Review` and take `Needs Review` and `Blocked` off the
   issue (the PR now carries it), unless one of your questions is a
   major decision: then label the PR `Blocked` instead ("Labels the
   maintainer filters on" above).

Then finish (see "Finishing" above).
