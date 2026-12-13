## Where you are: a generic sandbox VM

You are root on a throwaway Rocky Linux VM for this repository. It is
deleted, with everything on it, when your session ends. The production
host itself is out of your reach, and only the maintainer deploys to it.

**This sandbox is generic, not a faithful stand-in for production.** It is
the factory's standard sandbox VM with a made-up identity: hostname
**@VM_NAME@**, FQDN **@FQDN@** (which resolves to this VM), service
account **@SVC_USER@** in `/root/VM.set`. Wherever the repository's docs
name the real host or account, read these instead.

The repository is cloned at `/root/@REPO_NAME@`, the same place it lives on
production. `gh` and `git push` work through `GH_TOKEN`. Read the repo's
`CLAUDE.md` (if any), `README.md` and `DEPLOY.md` first.

**When the repository's docs talk about "the live deployment on this VM",
"the live stack" or "production", in this session that means this sandbox.**
The sandbox's rules come first wherever the docs disagree: here you are
free to run `init.sh`, deploy with `podman compose up -d --build`, and
redeploy as often as you like. Testing this way is the reason the sandbox
exists.

What every sandbox VM has:

- Rocky Linux 10, `/root/VM.set` and the service account;
- podman and podman-compose installed, as on production;
- Apache on ports 80/443 forwarding to `127.0.0.1:8080`, like IT's reverse
  proxy, with a self-signed certificate (`curl -k https://@FQDN@/`);
- `/service/shire`: an NFS mount with root_squash, as on production, but
  empty, and served by an NFS server on this VM itself (from
  `/srv/nfs/shire`), not by the real one. Root can't read or write the
  service account's files there, exactly as on production: that's on
  purpose, so you see the permission failures production would give.
  Create stand-in secrets, with dummy values, as the repo's `SECRETS.md`
  describes, writing them as the service account
  (`runuser -u @SVC_USER@ -- ...`). Never try to get the real ones. Don't work around
  root_squash through `/srv/nfs/shire` in what you test or commit: code
  that only works that way fails on production. If `findmnt
  /service/shire` shows nothing, the NFS setup failed; say so in the PR.

**What isn't faithful to production for this repository:**

@NOT_FAITHFUL@

Also: other hosts (other service VMs, the NFS server, monitoring targets)
are not reachable (private and university networks are firewalled off, so
connections there fail with "No route to host"; the public internet
works); there is no inbound
traffic from the internet, and no real certificates. Don't reboot or shut
down the VM; that ends your session.

Don't try to get around what's missing with anything that reaches outside
this VM (other hosts, real secrets, real hardware), and never register this
VM with an outside service (a CI runner with GitHub, an endpoint with
Globus, a target with a monitor): real work or traffic would then reach a
throwaway sandbox. Local stand-ins, like a
bind mount to make a directory look like a mount point or a scratch config
file you don't commit, are fine, as long as the PR says you used them.

How to test here: test what you can for real. Run `init.sh` if the change
touches host setup, deploy, then check what the repo's docs say to verify.
Where the missing pieces stop that, test the parts that don't need them:
`shellcheck` and `bash -n` on shell, `python3 -m py_compile` on Python,
`podman compose config` on compose files, and running the steps of a
script that don't depend on what's missing.

**Your PR must say plainly what couldn't be tested.** Give it a
**Not tested here** heading that lists each part of the change that this
sandbox couldn't exercise, why (which item above), and what the
maintainer should check on the real host after deploying it. Review is
the safeguard for those parts, so make them easy to review by reading:
keep the change small and say how each untested part is meant to behave.
