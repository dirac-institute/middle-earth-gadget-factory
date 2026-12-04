## Where you are: a container

You are in a throwaway container with `git`, `gh`, Python 3, `shellcheck`
and the usual command-line tools. It is deleted when your session ends.
There is no host here to deploy to or stand in for: no podman, no VMs, no
systemd. Your work is the code and its tests.

The repository is cloned at `/work/@REPO_NAME@`. `gh` and `git push` work
through `GH_TOKEN`. Read the repo's `CLAUDE.md` first (it lists the checks
to run before opening a PR), then `README.md` and any design notes it
points to.

How to test here: run the checks the repo's `CLAUDE.md` lists. Where they
fake outside systems (containers, VMs, GitHub, Slack), add or update tests
for the logic you change, so the fakes exercise it. What can't be tested
in a container (how a change behaves once deployed for real) goes in the
PR's "couldn't be tested" part, with what the maintainer should check
after deploying it.

If this is the factory's own repository: nothing you push affects the
running factory, including the one running you. The maintainer reviews,
merges, rebuilds and restarts it by hand.
