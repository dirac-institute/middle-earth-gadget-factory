# gadget-factory: notes for agents

This repo is the factory itself: the controller, prompts, config and
images that run agents against the Middle-earth service repos. Read
`DESIGN.md` first; `README.md` covers running it.

- Changes reach the running factory only when the maintainer merges, then
  rebuilds and restarts the container. Nothing you push affects a running
  factory.
- `config/autonomy.toml` is the only place the merge/deploy policy is
  written. Never restate that policy in prompts or code (they read it from
  there). Changing it is the maintainer's call: propose a change in an
  issue, with reasons, if it matters to the work; don't change it in a PR
  unprompted.
- Coding style: see "How to write code" in `prompts/common.md`. Python for
  logic; bash only to bootstrap into Python; heavy beginner-level comments
  in Containerfiles, YAML, TOML and Apache config.
- Test before opening a PR:
  ```bash
  python3 -m unittest discover -s tests
  shellcheck bin/factoryctl deploy/factory.sh images/agent/install-agent-tools.sh
  python3 -m py_compile factory/*.py factory/*/*.py images/agent/agent-entry.py
  ```
  The tests are offline (podman, qemu and GitHub are faked). Say in the PR
  what couldn't be tested that way. GitHub Actions runs the same three
  checks on every PR (`.github/workflows/checks.yml`); keep the two lists
  the same.
- Deferred work goes in issues on the factory repo (the prioritizer ranks
  them), not in files here.
- `service-repositories/` holds read-only submodules of the service repos,
  for reference. Don't change them here.
