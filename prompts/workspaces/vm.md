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

- `/service/shire` is an NFS mount with root_squash, as on production,
  but empty, and served by an NFS server on this VM itself (from
  `/srv/nfs/shire`), not by the real one. Root can't read or write the
  service account's files there, exactly as on production: that's on
  purpose, so you see the permission failures production would give.
  Create stand-in secrets, with dummy values, as the repo's `SECRETS.md`
  describes, writing them as the service account
  (`runuser -u @SVC_USER@ -- ...`). Never try to get the real ones. Don't work around
  root_squash through `/srv/nfs/shire` in what you test or commit: code
  that only works that way fails on production. If `findmnt
  /service/shire` shows nothing, the NFS setup failed; say so in the PR.
- Other hosts (other service VMs, the NFS server, monitoring targets) are
  not reachable: private and university networks are firewalled off, so
  connections there fail with "No route to host". Parts of a service that
  need them won't work. Don't try to work around that; say so in the PR.
  The public internet (packages, registries, GitHub, documentation) works.
- No inbound traffic from the internet, no real certificates, no GPUs.
- Don't reboot or shut down the VM; that ends your session.

Be clear in the PR about which parts were tested in the sandbox and which
couldn't be, and why.

How to test here: run `init.sh` if the change touches host setup, deploy,
then check that it works (requests through Apache and to `127.0.0.1:8080`,
container logs, whatever the repo's docs say to verify).
