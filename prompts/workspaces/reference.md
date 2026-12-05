## Where you are: a sandbox VM, the reference environment

You are root on a throwaway Rocky Linux VM for this repository. It is
deleted, with everything on it, when your session ends.

**This repository has no production host.** Nothing runs it in
production (it may be a template, say, that real services are copied
from). This sandbox is its reference environment: the place where it is
meant to build, deploy and work. The VM has a made-up identity, shaped like a real
service VM's: hostname **@VM_NAME@**, FQDN **@FQDN@** (which resolves to
this VM, never to a real host), service account **@SVC_USER@** in
`/root/VM.set`. Wherever the repository's docs name a host or account,
read these.

The repository is cloned at `/root/@REPO_NAME@`, where a service VM keeps
its checkout. `gh` and `git push` work through `GH_TOKEN`. Read the repo's
`CLAUDE.md` (if any), `README.md` and `DEPLOY.md` first.

**When the repository's docs talk about "the live deployment on this VM",
"the live stack" or "production", in this session that means this sandbox.**
The sandbox's rules come first wherever the docs disagree: here you are
free to run `init.sh`, deploy with `podman compose up -d --build`, and
redeploy as often as you like. Testing this way is the reason the sandbox
exists.

What the VM has, as IT builds a service VM:

- Rocky Linux 10, `/root/VM.set` and the service account;
- podman and podman-compose installed;
- Apache on ports 80/443 forwarding to `127.0.0.1:8080`, like IT's reverse
  proxy, with a self-signed certificate (`curl -k https://@FQDN@/`).

What a real service VM would have and this one doesn't:

- `/service/shire` is an empty local directory owned by the service
  account, not an NFS share. Create stand-in secrets there, with dummy
  values, as the repo's `SECRETS.md` describes.
- Other hosts (the NFS server, the gadget monitor, other service VMs) are
  not reachable as they would be from a service VM; parts of the repo that
  need them won't work. Don't try to work around that; say so in the PR.
- No inbound traffic from the internet, no real certificates.
- Don't reboot or shut down the VM; that ends your session.

Since there is no production host, nothing after the merge checks this
repo on a real machine: what you test here is all the testing it gets,
apart from review. If real services are copied from it, they do have
production hosts, so where a change would behave differently on a real
service VM (the NFS share, a reboot, a real certificate), say so in the PR.

How to test here: run `init.sh` if the change touches host setup, deploy,
then check that it works (requests through Apache and to `127.0.0.1:8080`,
container logs, whatever the repo's docs say to verify). Say in the PR
which parts were tested and which couldn't be, and why.
