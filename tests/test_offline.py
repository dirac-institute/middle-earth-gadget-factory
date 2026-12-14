"""Offline tests: the controller's logic with podman, qemu, GitHub and Slack faked.

    python3 -m unittest discover -s tests

Nothing here starts a container or VM or talks to the network, so it is
safe to run anywhere (including on the production host).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from factory import (accounting, agents, autonomy, board, config, cycle,  # noqa: E402
                     prompts, scheduler, usage, watch, workqueue)
from factory.providers.base import SessionResult  # noqa: E402

RESULT = '{{"type":"result","subtype":"success","is_error":false,"result":{}}}\n'


def login(access):
    return json.dumps({"claudeAiOauth": {"accessToken": access, "refreshToken": "r-" + access,
                                         "expiresAt": 0, "refreshTokenExpiresAt": 4102444800000}})


def plan_reading(five, week, five_reset="2026-12-05T06:00:00.123+00:00",
                 week_reset="2026-12-10T00:00:00+00:00"):
    return {"five_hour": float(five), "seven_day": float(week),
            "five_hour_resets_at": five_reset, "seven_day_resets_at": week_reset}


def protected_github(unprotected=(), bypass="never"):
    """A fake GitHub client where every repo's main has the ruleset, except `unprotected`."""
    gh = mock.MagicMock()
    gh.whoami.return_value = "someone"
    gh.default_branch.return_value = "main"
    full = [{"type": t, "ruleset_id": 7} for t in cycle.REQUIRED_RULES]
    gh.branch_rules.side_effect = lambda repo, branch: [] if repo in unprotected else full
    gh.ruleset.return_value = {"id": 7, "current_user_can_bypass": bypass}
    gh.open_blockers.return_value = []           # no issue waits on other work
    return gh


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "secrets").mkdir()
        (root / "secrets" / "github-token").write_text("fake\n")
        (root / "secrets" / "claude-credentials.json").write_text(login("a1"))
        env = {"FACTORY_STATE_DIR": str(root / "state"), "FACTORY_SECRETS_DIR": str(root / "secrets")}
        with mock.patch.dict(os.environ, env):
            self.cfg = config.load()
        self.cfg.queue_issue = "o/factory#1"
        self.cfg.project = 0        # the board tests turn it on
        # The plan's usage, as the (faked) usage endpoint reports it: plenty
        # of room unless a test changes it.
        self.plan = plan_reading(10, 20)
        usage = mock.patch("factory.providers.claude_code.ClaudeCode.plan_usage",
                           side_effect=lambda secrets: self.plan_now())
        usage.start()
        self.addCleanup(usage.stop)

    def plan_now(self):
        if isinstance(self.plan, Exception):
            raise self.plan
        return dict(self.plan)

    def tearDown(self):
        self.tmp.cleanup()


class TestPieces(Base):
    def test_autonomy_is_in_every_prompt_and_settings(self):
        text = autonomy.prompt_text(self.cfg.autonomy)
        self.assertIn("never merge", text)
        self.assertIn("Bash(gh pr merge:*)", autonomy.deny_rules(self.cfg.autonomy))
        self.assertIn("Edit(**/config/autonomy.toml)", autonomy.deny_rules(self.cfg.autonomy))
        p = prompts.render(self.cfg, "coder", REPO="o/r", REPO_NAME="r", ITEM_REF="o/r#1",
                           WORKSPACE=prompts.fragment("workspaces/vm", REPO_NAME="r", FQDN="h",
                                                    SVC_USER="astro-r"),
                           ITEM_NUMBER="1", ITEM_KIND="issue", ITEM_TITLE="@NOT_A_PLACEHOLDER@",
                           ITEM_URL="u", ITEM_NOTE="n", ITEM_BLOCKERS="none")
        self.assertIn(text, p)
        self.assertIn("@NOT_A_PLACEHOLDER@", p)

    def test_workspace_fragments_fill_completely(self):
        vm = prompts.fragment("workspaces/vm", REPO_NAME="r", FQDN="h.example.edu",
                              SVC_USER="astro-r")
        self.assertIn("runuser -u astro-r", vm)
        self.assertIn("h.example.edu", vm)
        box = prompts.fragment("workspaces/container", REPO_NAME="r")
        self.assertIn("/work/r", box)
        with self.assertRaises(ValueError):
            prompts.fragment("workspaces/vm", REPO_NAME="r")

    def test_repo_workspace_is_checked(self):
        with self.assertRaises(ValueError):
            config.Repo(name="x", github="o/x", workspace="sandbox")
        with self.assertRaises(ValueError):
            config.Repo(name="x", github="o/x", workspace="vm")      # no VM identity
        factory = self.cfg.repo("dirac-institute/middle-earth-gadget-factory")
        self.assertEqual(factory.workspace, "container")

    def test_generic_workspace(self):
        # A generic repo needs its not_faithful list, and gets a made-up identity.
        with self.assertRaises(ValueError):
            config.Repo(name="middle-earth-x", github="o/x", workspace="generic")
        r = config.Repo(name="middle-earth-x", github="o/x", workspace="generic",
                        not_faithful=["No GPU."])
        self.assertEqual((r.vm_name, r.fqdn, r.svc_user), ("x", "x.sandbox.test", "astro-x"))
        self.assertEqual((r.svc_uid, r.svc_gid), (config.GENERIC_UID, config.GENERIC_GID))
        self.assertTrue(r.workable and r.in_vm)
        # The list means nothing for a faithful VM or a container.
        with self.assertRaises(ValueError):
            config.Repo(name="x", github="o/x", workspace="container", not_faithful=["a"])
        # Postgres is the first generic repo, under its real short hostname.
        pg = self.cfg.repo("dirac-institute/middle-earth-postgres")
        self.assertEqual(pg.workspace, "generic")
        self.assertEqual((pg.vm_name, pg.fqdn), ("mpg", "mpg.sandbox.test"))
        self.assertTrue(pg.not_faithful)
        # The others: DTN takes the short name and account its scripts
        # check (deploy.sh's host table, init.sh's fixed ids); GPU the defaults.
        dtn = self.cfg.repo("dirac-institute/idac-uw-dtn")
        self.assertEqual((dtn.workspace, dtn.vm_name, dtn.fqdn), ("generic", "rohan1",
                                                                  "rohan1.sandbox.test"))
        self.assertEqual((dtn.svc_user, dtn.svc_uid, dtn.svc_gid),
                         ("astro-dtn", 1725455, 2121725455))
        gpu = self.cfg.repo("dirac-institute/middle-earth-gpu")
        self.assertEqual((gpu.workspace, gpu.vm_name, gpu.fqdn, gpu.svc_user),
                         ("generic", "gpu", "gpu.sandbox.test", "astro-gpu"))
        self.assertTrue(any("No GPU" in line for line in gpu.not_faithful))
        # service-example has no production host (issue #39): generic, with
        # the identity its sandbox always had, and a line saying so.
        ex = self.cfg.repo("dirac-institute/middle-earth-service-example")
        self.assertEqual((ex.workspace, ex.vm_name, ex.fqdn, ex.svc_user, ex.svc_uid, ex.svc_gid),
                         ("generic", "example", "example.astro.washington.edu",
                          "astro-example", 1900001, 2100001))
        self.assertTrue(any("no production host" in line for line in ex.not_faithful))
        self.assertEqual([r.name for r in self.cfg.repos if r.workspace == "generic"],
                         ["middle-earth-service-example", "middle-earth-postgres",
                          "middle-earth-gpu", "idac-uw-dtn"])
        # LSDB has no token yet (factory issue #9).
        self.assertEqual(self.cfg.repo("lincc-frameworks/middle-earth-lsdb").workspace, "none")

    def test_generic_prompt_lists_what_isnt_faithful(self):
        pg = self.cfg.repo("dirac-institute/middle-earth-postgres")
        text = cycle.workspace_prompt(pg)
        self.assertIn("Where you are: a generic sandbox VM", text)
        self.assertIn("mpg.sandbox.test", text)
        self.assertIn("/root/middle-earth-postgres", text)
        self.assertIn("Not tested here", text)
        for line in pg.not_faithful:
            self.assertIn(f"- {line}", text)
        # Each workspace a repo can have renders with no placeholder left over.
        for repo in self.cfg.repos:
            if repo.workable:
                self.assertNotRegex(cycle.workspace_prompt(repo), r"@[A-Z_]+@", repo.name)
        # Every generic repo's coder sees its own list and identity, and the
        # rule against registering the sandbox with outside services.
        for repo in self.cfg.repos:
            if repo.workspace == "generic":
                text = cycle.workspace_prompt(repo)
                self.assertIn(f"hostname\n**{repo.vm_name}**", text)
                self.assertIn("never register this\nVM", text)
                for line in repo.not_faithful:
                    self.assertIn(f"- {line}", text)

    def test_prioritizer_sees_what_isnt_faithful(self):
        pg = self.cfg.repo("dirac-institute/middle-earth-postgres")
        row = cycle.repo_row(pg)
        self.assertTrue(row.startswith("yes: a generic sandbox VM"))
        self.assertIn("Not faithful: ", row)
        self.assertNotIn("|", row)
        self.assertTrue(cycle.repo_row(self.cfg.repo("lincc-frameworks/middle-earth-lsdb"))
                        .startswith("no: "))

    def test_show_prompt_for_each_workspace(self):
        import contextlib
        import io
        from factory.__main__ import main
        for ws in ["vm", "generic", "container"]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch("factory.config.load",
                                                             return_value=self.cfg):
                self.assertEqual(main(["show-prompt", "coder", "--workspace", ws]), 0)
            self.assertIn("## Where you are", out.getvalue())
        # The prioritizer's prompt, with sample values, also renders in full
        # (render() raises on a placeholder left unfilled).
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("factory.config.load",
                                                         return_value=self.cfg):
            self.assertEqual(main(["show-prompt", "prioritizer"]), 0)
        self.assertIn("/run/factory/out/board.json", out.getvalue())

    def test_missing_placeholder_is_an_error(self):
        with self.assertRaises(ValueError):
            prompts.render(self.cfg, "coder", REPO="o/r")

    def test_sandbox_cloud_init(self):
        import re
        for repo in [r for r in self.cfg.repos if r.in_vm]:
            text = agents.sandbox_user_data(self.cfg, repo).replace("@SSH_PUBKEY@", "ssh-ed25519 AAAA k")
            self.assertEqual(re.findall(r"@[A-Z_]+@", text), [], repo.name)
            # /service/shire is an NFS mount with root_squash, as on production
            # (factory issue #11), not a plain directory.
            self.assertRegex(text, r"/srv/nfs/shire 127\.0\.0\.1\([^)]*\broot_squash\b")
            self.assertNotIn("no_root_squash", text)
            self.assertRegex(text, r"127\.0\.0\.1:/srv/nfs/shire /service/shire nfs ")
            try:
                import yaml
            except ImportError:
                continue
            data = yaml.safe_load(text)
            self.assertEqual(data["fqdn"], repo.fqdn)
            self.assertEqual(data["timezone"], "America/Los_Angeles")
            files = {f["path"]: f["content"] for f in data["write_files"]}
            self.assertIn("ProxyPass", files["/etc/httpd/conf.d/zz-sandbox-host.conf"])
            self.assertNotIn("<VirtualHost", files["/etc/httpd/conf.d/ssl.conf"])
            self.assertIn("setenforce 0", str(data["runcmd"]))
            fstab = next(f for f in data["write_files"] if f["path"] == "/etc/fstab")
            self.assertTrue(fstab["append"])
            runcmd = [list(map(str, c)) for c in data["runcmd"]]
            # Ownership is set on the server side, before mounting: root
            # can't chown through root_squash.
            chown = runcmd.index(["chown", f"{repo.svc_user}:{repo.svc_user}", "/srv/nfs/shire"])
            self.assertLess(chown, runcmd.index(["mount", "/service/shire"]))
            self.assertLess(runcmd.index(["systemctl", "enable", "--now", "nfs-server"]),
                            runcmd.index(["mount", "/service/shire"]))

    def test_queue_from_board(self):
        cards = [card(1, "Triage"), card(2, "Ready"), card(3, "Ready", state="CLOSED"),
                 card(4, "Ready", repo="a/b")]
        q = workqueue.from_board(cards, {"o/r#2": "first"})
        self.assertEqual([e.ref for e in q], ["o/r#2", "a/b#4"])
        self.assertEqual((q[0].repo, q[0].number, q[0].note), ("o/r", 2, "first"))
        self.assertEqual(q[1].note, "")

    def test_schedule(self):
        self.cfg.schedule_times = {"session": ["01:00", "23:30"], "login-check": ["09:00"]}
        self.assertEqual(scheduler.due(self.cfg, datetime(2026, 1, 2, 1, 5), {}),
                         ("session", "2026-01-02 01:00"))
        self.assertIsNone(scheduler.due(self.cfg, datetime(2026, 1, 2, 1, 5),
                                        {"session": "2026-01-02 01:00"}))
        self.assertIsNone(scheduler.due(self.cfg, datetime(2026, 1, 2, 2, 30), {}))
        self.assertEqual(scheduler.due(self.cfg, datetime(2026, 1, 2, 9, 1), {"session": "2026-01-02 01:00"}),
                         ("login-check", "2026-01-02 09:00"))
        # A window that runs past midnight.
        self.assertEqual(scheduler.due(self.cfg, datetime(2026, 1, 3, 0, 10), {"session": "2026-01-02 01:00"}),
                         ("session", "2026-01-02 23:30"))


class TestGuard(Base):
    """The pre-command guard built from config/autonomy.toml."""

    ENTRY = Path(__file__).resolve().parent.parent / "images" / "agent" / "agent-entry.py"

    def guard(self, command):
        import subprocess
        env = {**os.environ, "FACTORY_GUARD": json.dumps(autonomy.guard_rules(self.cfg.autonomy))}
        event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        return subprocess.run([sys.executable, str(self.ENTRY), "guard"], input=event,
                              capture_output=True, text=True, env=env)

    def test_blocks_merges(self):
        for cmd in ["gh pr merge 12 --squash",
                    "cd /root/x && gh pr merge --auto 3",
                    "gh api -X PUT repos/dirac-institute/middle-earth-ztf/pulls/12/merge",
                    'gh api -X PUT "repos/$REPO/pulls/${N}/merge"',
                    "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
                    "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {}) {x} }'",
                    "curl -X PUT -H \"Authorization: Bearer $GH_TOKEN\" https://api.github.com/repos/o/r/pulls/5/merge",
                    "gh pr review 7 --approve"]:
            r = self.guard(cmd)
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn("config/autonomy.toml", r.stderr)

    def test_allows_normal_work(self):
        for cmd in ["git push -u origin factory/12-fix-main-page",
                    "gh pr create --title 'Merge the two configs' --body x",
                    "gh pr view 12 --comments",
                    "gh pr review 7 --comment -b 'looks fine'",
                    "gh api repos/o/r/pulls/12/comments",
                    "git merge origin/main"]:
            self.assertEqual(self.guard(cmd).returncode, 0, cmd)

    def test_fails_closed_without_rules(self):
        import subprocess
        env = {k: v for k, v in os.environ.items() if k != "FACTORY_GUARD"}
        r = subprocess.run([sys.executable, str(self.ENTRY), "guard"], input="{}",
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 2)

    def test_hook_is_in_agent_settings(self):
        from factory.providers.claude_code import ClaudeCode
        spec = ClaudeCode("1").launch_spec(model="", max_turns=1, deny_rules=[],
                                           guard_rules=autonomy.guard_rules(self.cfg.autonomy),
                                           workdir="/w", prompt_file="/p")
        hook = spec["home_files"][".claude/settings.json"]["hooks"]["PreToolUse"][0]
        self.assertEqual(hook["matcher"], "Bash")
        self.assertIn("agent-entry.py guard", hook["hooks"][0]["command"])
        self.assertTrue(spec["guard"])


class TestRun(Base):
    """A whole run, with each outside system replaced by a fake."""

    def fake_container(self, cfg, *, name, run_dir, secrets_dir, transcript, timeout_s,
                       idle_s=0, state_dir=None, interactive_argv=None):
        spec = json.loads((run_dir / "launch.json").read_text())
        # Secrets are on a tmpfs directory and only the ones asked for.
        self.assertTrue(str(secrets_dir).startswith("/dev/shm/"))
        wanted = set(spec["secrets_env"].values()) | set(spec["home_secret_files"].values())
        self.assertEqual(sorted(os.listdir(secrets_dir)), sorted(wanted))
        self.calls.append(name)
        # Pretend Claude Code refreshed its login during the session.
        keep, mount = state_dir
        self.assertEqual(mount, "/root/.claude")
        self.refreshes += 1
        (keep / ".credentials.json").write_text(login(f"refreshed-{self.refreshes}"))
        if name == "factory-health-check":
            transcript.write_text(RESULT.format(json.dumps("OK")))
        elif name.startswith("factory-coder-"):
            # The factory repo is worked on in a container, with its own clone.
            self.assertEqual(spec["clone"], [{"repo": "dirac-institute/middle-earth-gadget-factory",
                                              "dest": "/work/middle-earth-gadget-factory"}])
            self.assertIn("Where you are: a container", (run_dir / "prompt.md").read_text())
            self.assertEqual(sorted(spec["secrets_env"]), ["GH_TOKEN"])
            transcript.write_text(RESULT.format(json.dumps("done\nFACTORY_RESULT: worked")))
        else:
            self.assertIn("bypassPermissions", spec["argv"])
            self.assertIn("Bash(gh pr merge:*)", spec["home_files"][".claude/settings.json"]["permissions"]["deny"])
            self.prompts.append((run_dir / "prompt.md").read_text())
            # The opening pass ranks QUEUE; the closing one leaves the board be.
            if not (run_dir / "out" / "board.json").exists():
                (run_dir / "out" / "board.json").write_text(json.dumps({"items": [
                    {"ref": ref, "status": "Ready", "size": "S", "note": note}
                    for ref, note in QUEUE if name.endswith("-opening")]}))
            transcript.write_text(RESULT.format(json.dumps("queued\nFACTORY_RESULT: worked")))
        return 0

    def fake_sandbox(self, ctx, agent, *, label, prompt, repo, extra_env=None):
        self.sandboxed.append((repo.name, label))
        self.prompts.append(prompt)
        self.assertIn("Work only on this item", prompt)
        if repo.workspace == "generic":
            self.assertIn("Where you are: a generic sandbox VM", prompt)
            self.assertIn(repo.not_faithful[0], prompt)
        else:
            self.assertIn("Where you are: a sandbox VM", prompt)
        s = SessionResult(True, "done\nFACTORY_RESULT: worked", False)
        return agents.Outcome(s, "worked", ctx.run_dir / f"{label}.jsonl")

    def setUp(self):
        super().setUp()
        self.sandboxed, self.calls, self.prompts, self.refreshes = [], [], [], 0

    def board(self):
        """The board for a run: QUEUE's items, in Triage, and their repos' open items."""
        self.cfg.project = 7
        project = FakeProject([board.Card("c" + ref, ref, "OPEN", "Triage", "") for ref, _ in QUEUE],
                              {r.github: [] for r in self.cfg.repos})
        return project

    def github(self):
        gh = protected_github()
        gh.item.side_effect = lambda repo, n: {"state": "open", "title": "t", "html_url": "u",
                                               "labels": []}
        # ztf#12 gets a PR from its session (labelled Needs Review); service-example#5
        # gets one too, labelled Blocked: a major decision is waiting.
        prs = {"dirac-institute/middle-earth-ztf": [
                   {"body": "Part of #12", "labels": [{"name": "Needs Review"}]},
                   {"body": "Closes #1234 and other/repo#12", "labels": [{"name": "Blocked"}]}],
               "dirac-institute/middle-earth-service-example": [
                   {"body": "Closes dirac-institute/middle-earth-service-example#5",
                    "labels": [{"name": "Blocked"}]}]}
        gh.open_pulls.side_effect = lambda repo: prs.get(repo, [])
        return gh

    def run_session(self, gh, project, **kw):
        with mock.patch("factory.containers.run_agent", kw.get("container", self.fake_container)), \
             mock.patch("factory.agents.run_in_sandbox", kw.get("sandbox", self.fake_sandbox)), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.open_project", return_value=project), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            self.assertTrue(cycle.run(self.cfg, **kw.get("run", {})))
        return post

    def test_full_run(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 4
        post = self.run_session(gh, project)
        # The lsdb repo has no workspace, so it is skipped; postgres has a
        # generic VM, so it isn't. Order is Ready's.
        self.assertEqual(self.sandboxed, [("middle-earth-ztf", "coder-1"),
                                          ("middle-earth-service-example", "coder-2"),
                                          ("middle-earth-postgres", "coder-4")])
        # The prioritizer's note reaches the coder.
        self.assertIn("chose it for this session: first", self.prompts[1])
        # Prioritization opens and closes the session; the factory item is
        # coded in a container, then its PRs are checked against the policy.
        self.assertEqual(self.calls, ["factory-health-check", "factory-prioritizer-opening",
                                      "factory-coder-3", "factory-prioritizer-closing"])
        # Each card went to the column its result and labels call for: a PR
        # labelled Needs Review, one labelled Blocked, and no PR (back to Ready).
        self.assertEqual(project.card("dirac-institute/middle-earth-ztf#12").status, "Needs review")
        self.assertEqual(project.card("dirac-institute/middle-earth-service-example#5").status,
                         "Blocked")
        self.assertEqual(project.column("Ready"), ["lincc-frameworks/middle-earth-lsdb#3",
                                                   "dirac-institute/middle-earth-gadget-factory#9",
                                                   "dirac-institute/middle-earth-postgres#10"])
        moves = [c for c in project.calls if c[0] == "set" and c[3] == "In progress"]
        self.assertEqual(len(moves), 4)
        # The closing pass is told where they went, and doesn't take the
        # controller's moves for the maintainer's.
        closing = self.prompts[-1]
        self.assertIn("- dirac-institute/middle-earth-ztf#12: worked, moved to Needs review", closing)
        self.assertIn("still holds to:\n\n(none)\n", closing)
        self.assertIn("dirac-institute/middle-earth-ztf#12 (size S): first", closing)
        # One comment per item worked; the queue issue is gone.
        self.assertEqual(gh.comment.call_count, 4)
        self.assertIn("Factory controller", gh.comment.call_args_list[0][0][2])
        self.assertIn("moved to Needs review", gh.comment.call_args_list[0][0][2])
        gh.set_issue_body.assert_not_called()
        self.assertIn("4 coding session(s)", post.call_args[0][1])
        # Each refreshed login was saved back, the previous one kept aside.
        secrets_dir = self.cfg.secrets_dir
        saved = json.loads((secrets_dir / "claude-credentials.json").read_text())
        self.assertEqual(saved["claudeAiOauth"]["accessToken"], "refreshed-4")
        self.assertTrue((secrets_dir / ".claude-credentials.json.prev").exists())
        self.assertEqual(os.stat(secrets_dir / "claude-credentials.json").st_mode & 0o777, 0o600)

    def test_card_dragged_to_the_top_is_worked_next(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 2
        real = self.fake_sandbox

        def sandbox(ctx, agent, **kw):
            if not self.sandboxed:      # during the first session, the maintainer drags
                project.drag("dirac-institute/middle-earth-postgres#10", top=True)
            return real(ctx, agent, **kw)

        self.run_session(gh, project, sandbox=sandbox)
        self.assertEqual(self.sandboxed, [("middle-earth-ztf", "coder-1"),
                                          ("middle-earth-postgres", "coder-2")])
        # The closing pass sees the drag as the maintainer's.
        self.assertIn("dirac-institute/middle-earth-postgres#10: placed at the top of Ready",
                      self.prompts[-1])

    def test_session_results_move_cards(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 4
        results = iter(["needs-input", "nothing-to-do", "blocked"])

        def sandbox(ctx, agent, *, label, **kw):
            self.sandboxed.append(label)
            result = next(results)
            return agents.Outcome(SessionResult(True, "FACTORY_RESULT: " + result, False),
                                  result, ctx.run_dir / f"{label}.jsonl")

        gh.open_pulls.side_effect = lambda repo: []
        post = self.run_session(gh, project, sandbox=sandbox)
        # needs-input with no label: Blocked. nothing-to-do: Triage, to be judged
        # again. blocked (the environment): back to Ready, and the run stops.
        self.assertEqual(project.card("dirac-institute/middle-earth-ztf#12").status, "Blocked")
        self.assertEqual(project.card("dirac-institute/middle-earth-service-example#5").status,
                         "Triage")
        self.assertEqual(project.card("dirac-institute/middle-earth-postgres#10").status, "Ready")
        # worked, but no PR (the factory item, in a container): more to do, so Ready.
        self.assertEqual(project.card("dirac-institute/middle-earth-gadget-factory#9").status,
                         "Ready")
        self.assertEqual(len(self.sandboxed), 3)
        self.assertIn("ended **blocked**. Its card was moved to Ready",
                      gh.comment.call_args_list[-1][0][2])
        self.assertIn("4 coding session(s)", post.call_args[0][1])

    def test_idle_session_is_stopped_and_its_card_goes_back_to_ready(self):
        gh, project = self.github(), self.board()
        limits = {}

        def container(cfg, *, name, transcript, timeout_s, idle_s=0, **kw):
            limits[name] = idle_s
            if name.startswith("factory-coder-"):
                transcript.write_text('{"type":"system"}\n')     # then nothing more
                return watch.IDLE
            return self.fake_container(cfg, name=name, transcript=transcript,
                                       timeout_s=timeout_s, idle_s=idle_s, **kw)

        self.run_session(gh, project, container=container)
        # Each agent's idle limit comes from its config (30 minutes as shipped);
        # the health check has none.
        self.assertEqual(limits["factory-prioritizer-opening"], 30 * 60)
        coder = [n for n in limits if n.startswith("factory-coder-")]
        self.assertEqual([limits[n] for n in coder], [30 * 60])
        self.assertEqual(limits["factory-health-check"], 0)
        self.assertEqual(project.card("dirac-institute/middle-earth-gadget-factory#9").status,
                         "Ready")
        said = [c[0][2] for c in gh.comment.call_args_list
                if c[0][1] == 9 and "ended **idle**" in c[0][2]]
        self.assertEqual(len(said), 1)

    def test_card_moved_during_a_session_is_left_alone(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 1
        real = self.fake_sandbox

        def sandbox(ctx, agent, **kw):
            project.drag("dirac-institute/middle-earth-ztf#12", "Backlog")
            return real(ctx, agent, **kw)

        self.run_session(gh, project, sandbox=sandbox)
        self.assertEqual(project.card("dirac-institute/middle-earth-ztf#12").status, "Backlog")
        self.assertIn("left in Backlog", gh.comment.call_args[0][2])

    def test_board_rules_hold_in_a_run(self):
        gh, project = self.github(), self.board()
        project.items["dirac-institute/middle-earth-ztf"] = [
            ("z13", "dirac-institute/middle-earth-ztf#13")]
        project.cards.append(board.Card("f7", "dirac-institute/middle-earth-gadget-factory#7",
                                        "OPEN", "Backlog", ""))
        self.cfg.max_coding_sessions = 1

        def container(cfg, *, name, run_dir, **kw):
            if name.endswith("-opening"):
                (run_dir / "out" / "board.json").write_text(json.dumps({"items": [
                    {"ref": "dirac-institute/middle-earth-ztf#13", "status": "Blocked"},
                    {"ref": "dirac-institute/middle-earth-gadget-factory#7", "status": "Ready"},
                    {"ref": "dirac-institute/middle-earth-ztf#12", "status": "In progress"},
                    {"ref": "dirac-institute/middle-earth-postgres#10", "status": "Ready"}]}))
            return self.fake_container(cfg, name=name, run_dir=run_dir, **kw)

        self.run_session(gh, project, container=container)
        # The sync added #13 before the first pass, and the prompt showed it.
        self.assertIn("- dirac-institute/middle-earth-ztf#13", self.prompts[0])
        self.assertIn("/run/factory/out/board.json", self.prompts[0])
        self.assertEqual(project.column("Blocked"), ["dirac-institute/middle-earth-ztf#13"])
        # Backlog is the maintainer's; In progress the controller's.
        self.assertEqual(project.column("Backlog"), ["dirac-institute/middle-earth-gadget-factory#7"])
        self.assertEqual(project.card("dirac-institute/middle-earth-ztf#12").status, "Triage")
        self.assertEqual(self.sandboxed, [("middle-earth-postgres", "coder-1")])
        self.assertTrue((self.cfg.state() / board.SNAPSHOT).exists())

    def test_unreadable_board_stops_a_session_but_not_an_item_run(self):
        gh = self.github()
        self.cfg.project = 7
        with mock.patch("factory.containers.run_agent", self.fake_container), \
             mock.patch("factory.agents.run_in_sandbox", self.fake_sandbox), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.open_project", side_effect=board.BoardError("no project")), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            self.assertTrue(cycle.run(self.cfg))
            self.assertEqual(self.calls, ["factory-health-check"])
            # The board holds the queue, so nothing is coded; one named item still is.
            self.assertTrue(cycle.run(self.cfg, item="dirac-institute/middle-earth-ztf#12"))
        self.assertEqual(self.sandboxed, [("middle-earth-ztf", "coder-1")])
        needs = [c[0][1] for c in post.call_args_list if "needs you" in c[0][1]]
        self.assertEqual(len(needs), 1)               # reported once, not per run
        self.assertIn("Projects: Read and write", needs[0])
        self.assertIn("ended **worked**.", gh.comment.call_args[0][2])

    def test_item_run_moves_its_card(self):
        gh, project = self.github(), self.board()
        self.run_session(gh, project, run={"item": "dirac-institute/middle-earth-ztf#12"})
        self.assertEqual(self.calls, ["factory-health-check"])      # no prioritizer
        self.assertEqual(project.card("dirac-institute/middle-earth-ztf#12").status, "Needs review")

    # ── the plan-usage gate (factory/usage.py) ──────────────────────────────

    def usage_records(self):
        return usage.load(self.cfg.state_dir)

    def test_usage_is_recorded_and_reported(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 1
        post = self.run_session(gh, project)
        recs = self.usage_records()
        self.assertEqual([(r["kind"], r["label"], r["item"]) for r in recs],
                         [("prioritizer", "prioritizer-opening", ""),
                          ("coder", "coder-1", "dirac-institute/middle-earth-ztf#12"),
                          ("prioritizer", "prioritizer-closing", "")])
        self.assertEqual(recs[1]["before"]["five_hour"], 10.0)
        self.assertEqual(recs[1]["five_hour_used"], 0.0)
        summary = post.call_args[0][1]
        self.assertIn("Plan usage: 5-hour window 10% → 10% (+0), week 20% → 20% (+0).", summary)
        self.assertIn("coder-1 dirac-institute/middle-earth-ztf#12 +0", summary)
        self.assertNotIn("held back", summary)

    def test_gate_stops_coding_when_the_window_fills(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 6
        # Pinned so the arithmetic below doesn't follow config/factory.toml.
        self.cfg.usage_five_hour_buffer = 15
        self.plan = plan_reading(30, 20)

        def sandbox(ctx, agent, *, label, prompt, repo, extra_env=None):
            self.sandboxed.append((repo.name, label))
            self.plan = plan_reading(self.plan["five_hour"] + 20, self.plan["seven_day"] + 2)
            return agents.Outcome(SessionResult(True, "FACTORY_RESULT: worked", False), "worked",
                                  ctx.run_dir / f"{label}.jsonl")

        post = self.run_session(gh, project, sandbox=sandbox)
        # Needs: 15 (a coder's default) + 5 (the closing pass) + 15 buffer at
        # 30%; then the 20 the first session took (the opening pass, just
        # recorded, took 0), at 50%; at 70%, no room.
        self.assertEqual(self.sandboxed, [("middle-earth-ztf", "coder-1"),
                                          ("middle-earth-service-example", "coder-2")])
        self.assertEqual(self.calls[-1], "factory-prioritizer-closing")
        # The third card wasn't started.
        self.assertEqual(project.card("dirac-institute/middle-earth-gadget-factory#9").status,
                         "Ready")
        recs = self.usage_records()
        self.assertEqual([r.get("five_hour_used") for r in recs], [0.0, 20.0, 20.0, 0.0])
        self.assertEqual([r.get("week_used") for r in recs], [0.0, 2.0, 2.0, 0.0])
        summary = post.call_args[0][1]
        self.assertIn("5-hour window 30% → 70% (+40), week 20% → 24% (+4)", summary)
        self.assertIn("Sessions held back: no room in the plan for a coder session: "
                      "5-hour window 70% + 20 + 15 buffer", summary)

    def test_gate_learns_from_recorded_sessions(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 1
        self.cfg.usage_five_hour_buffer = 15    # pinned, as above
        self.cfg.state()
        old = {"kind": "coder", "label": "coder-1", "five_hour_used": 45.0, "week_used": 1.0}
        (self.cfg.state_dir / usage.RECORD).write_text(json.dumps(old) + "\n" + "not json\n")
        # 41 + 45 + 15 > 100 (the opening pass, just recorded, took 0).
        self.plan = plan_reading(41, 20)
        post = self.run_session(gh, project)
        self.assertEqual(self.sandboxed, [])
        self.assertIn("coder 45/1 (max of last 1)", post.call_args[0][1])

    def test_usage_command(self):
        import contextlib
        import io
        from factory.__main__ import main
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 1
        self.run_session(gh, project)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("factory.config.load",
                                                         return_value=self.cfg):
            self.assertEqual(main(["usage", "5"]), 0)
        text = out.getvalue()
        self.assertIn("now: 5-hour window 10%, week 20%", text)
        self.assertIn("coder-1", text)
        self.assertIn("dirac-institute/middle-earth-ztf#12", text)
        self.assertIn("coder: 5-hour window per session, last 1: median 0, max 0", text)

    def test_gate_keeps_the_week_buffer(self):
        gh, project = self.github(), self.board()
        self.plan = plan_reading(0, 70)         # 70 + 1 + 30 > 100: not even the prioritizer
        post = self.run_session(gh, project)
        self.assertEqual(self.calls, ["factory-health-check"])
        self.assertEqual(self.sandboxed, [])
        self.assertIn("no room in the plan for a prioritizer session", post.call_args[0][1])
        self.assertEqual(self.usage_records(), [])

    def test_no_usage_reading_holds_sessions_back_and_is_reported_once(self):
        gh, project = self.github(), self.board()
        self.plan = RuntimeError("HTTP Error 500")
        post = self.run_session(gh, project)
        self.assertEqual(self.calls, ["factory-health-check"])
        needs = [c[0][1] for c in post.call_args_list if "needs you" in c[0][1]]
        self.assertEqual(len(needs), 1)
        self.assertIn("couldn't read the Claude plan usage", needs[0])
        self.assertIn("gate = false", needs[0])
        self.assertIn("Plan usage: unavailable (RuntimeError: HTTP Error 500)", post.call_args[0][1])
        # The next run doesn't repeat the message; one that can read it says so.
        post = self.run_session(gh, project)
        self.assertFalse([c for c in post.call_args_list if "needs you" in c[0][1]])
        self.plan = plan_reading(10, 20)
        post = self.run_session(gh, project)
        self.assertTrue([c for c in post.call_args_list if "plan usage again" in c[0][1]])

    def test_gate_off_runs_anyway_and_still_reports(self):
        gh, project = self.github(), self.board()
        self.cfg.usage_gate = False
        self.cfg.max_coding_sessions = 1
        self.plan = RuntimeError("HTTP Error 500")
        post = self.run_session(gh, project)
        self.assertEqual(self.sandboxed, [("middle-earth-ztf", "coder-1")])
        self.assertFalse([c for c in post.call_args_list if "needs you" in c[0][1]])
        self.plan = plan_reading(99, 99)
        post = self.run_session(gh, project)
        self.assertIn("Plan usage: 5-hour window 99%", post.call_args[0][1])

    # ── the run's accounting (factory/accounting.py) ────────────────────────

    def test_run_is_accounted(self):
        gh, project = self.github(), self.board()
        self.cfg.max_coding_sessions = 2

        def sandbox(ctx, agent, *, label, prompt, repo, extra_env=None):
            self.sandboxed.append((repo.name, label))
            self.plan = plan_reading(self.plan["five_hour"] + 5, self.plan["seven_day"] + 1)
            s = SessionResult(True, "FACTORY_RESULT: worked", False, turns=40, cost_usd=3.5,
                              api_minutes=20.0,
                              tokens={"input": 1000, "output": 9000, "cache_read": 1_000_000,
                                      "cache_write": 40_000},
                              models={"opus": {"input": 1000, "output": 9000,
                                               "cache_read": 1_000_000, "cache_write": 40_000,
                                               "cost_usd": 3.5}},
                              context={"first": 30_000, "peak": 140_000, "window": 200_000,
                                       "compactions": 1})
            return agents.Outcome(s, "worked", ctx.run_dir / f"{label}.jsonl")

        post = self.run_session(gh, project, sandbox=sandbox)
        runs = accounting.load(self.cfg.state_dir)
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual((run["kind"], run["ended"]), ("session", "ok"))
        self.assertEqual([s["label"] for s in run["sessions"]],
                         ["prioritizer-opening", "coder-1", "coder-2", "prioritizer-closing"])
        coder = run["sessions"][1]
        # The size is the card's when the session started (the opening pass set it).
        self.assertEqual({k: coder[k] for k in ("item", "size", "result", "turns", "cost_usd",
                                                "five_hour_used", "week_used")},
                         {"item": "dirac-institute/middle-earth-ztf#12", "size": "S",
                          "result": "worked", "turns": 40, "cost_usd": 3.5,
                          "five_hour_used": 5.0, "week_used": 1.0})
        self.assertEqual({k: coder[k] for k in ("api_minutes", "context_first", "context_peak",
                                                "context_window", "compactions")},
                         {"api_minutes": 20.0, "context_first": 30_000, "context_peak": 140_000,
                          "context_window": 200_000, "compactions": 1})
        self.assertEqual(coder["models"]["opus"]["cost_usd"], 3.5)
        self.assertEqual(run["sessions"][0]["result"], "worked")
        totals = run["totals"]
        self.assertEqual((totals["sessions"], totals["coding_sessions"], totals["turns"],
                          totals["cost_usd"], totals["five_hour_used"], totals["week_used"]),
                         (4, 2, 80, 7.0, 10.0, 2.0))
        self.assertEqual(totals["tokens"], {"input": 2000, "output": 18000,
                                            "cache_read": 2_000_000, "cache_write": 80_000})
        self.assertEqual(totals["api_minutes"], 40.0)
        self.assertEqual(totals["time_limit_minutes"], self.cfg.run_limit_minutes)
        summary = post.call_args[0][1]
        self.assertIn("Run totals: 4 agent session(s) (2 coding), 0 of "
                      f"{self.cfg.run_limit_minutes} minutes, 80 turns, "
                      "2.1M tokens (2.0M cache reads, 18k output), $7.00 at list price, "
                      "5-hour window +10, week +2.", summary)
        # The comment on the item says what its session took.
        first = gh.comment.call_args_list[0][0][2]
        self.assertIn("It took 0 min, 40 turns, 1.1M tokens (1.0M cache reads, 9k output), "
                      "context 30k at the start, 140k at most of 200k, compacted once, "
                      "$3.50 at list price, "
                      "+5 points of the 5-hour window.", first)
        # The next run's prioritizer sees it, by size.
        self.prompts = []
        self.run_session(gh, project, sandbox=sandbox)
        self.assertIn("| S | 2 | 0 | 3.50 | 5 | worked 2 |", self.prompts[0])
        self.assertIn("at most 2 coding\nsessions", self.prompts[0])
        self.assertEqual(len(accounting.load(self.cfg.state_dir)), 2)

    def test_crashed_run_is_still_accounted(self):
        gh, project = self.github(), self.board()

        def sandbox(ctx, agent, **kw):
            raise RuntimeError("boom")

        self.run_session(gh, project, sandbox=sandbox)
        run = accounting.load(self.cfg.state_dir)[-1]
        self.assertEqual(run["ended"], "crashed")
        self.assertEqual([s["label"] for s in run["sessions"]], ["prioritizer-opening"])

    def test_login_check_is_not_accounted(self):
        with mock.patch("factory.containers.run_agent", self.fake_container), \
             mock.patch("factory.cycle.GitHub", return_value=protected_github()), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post"):
            cycle.run(self.cfg, "login-check")
        self.assertEqual(accounting.load(self.cfg.state_dir), [])

    def test_missing_secret_aborts_and_notifies(self):
        (self.cfg.secrets_dir / "claude-credentials.json").unlink()
        with mock.patch("factory.cycle.GitHub"), \
             mock.patch("factory.notify.post") as post, \
             mock.patch("factory.containers.run_agent") as run_agent:
            cycle.run(self.cfg)
        run_agent.assert_not_called()
        self.assertIn("needs you", post.call_args[0][1])

    def test_rejected_login_aborts_with_refresh_instructions(self):
        def rejected(cfg, *, transcript, **kw):
            transcript.write_text('{"type":"result","subtype":"success","is_error":true,'
                                  '"result":"Invalid API key · Please run /login"}\n')
            return 1
        gh = mock.MagicMock()
        with mock.patch("factory.containers.run_agent", rejected), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            cycle.run(self.cfg)
            # The daytime check finds it again: reported once, not twice.
            cycle.run(self.cfg, "login-check")
        self.assertEqual(post.call_count, 1)
        self.assertIn("ctl login", post.call_args[0][1])
        self.assertIn("on hold", post.call_args[0][1])
        gh.set_issue_body.assert_not_called()
        gh.branch_rules.side_effect = protected_github().branch_rules.side_effect
        gh.ruleset.return_value = {"current_user_can_bypass": "never"}

        # Fixed: the next check says so, once.
        def ok(cfg, *, transcript, **kw):
            transcript.write_text(RESULT.format(json.dumps("OK")))
            return 0
        with mock.patch("factory.containers.run_agent", ok), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            cycle.run(self.cfg, "login-check")
            cycle.run(self.cfg, "login-check")
        self.assertEqual(post.call_count, 1)
        self.assertIn("works again", post.call_args[0][1])

    def test_unprotected_repo_is_skipped_and_reported_once(self):
        def ok(cfg, *, transcript, **kw):
            transcript.write_text(RESULT.format(json.dumps("OK")))
            return 0
        self.sandboxed = []
        ztf = "dirac-institute/middle-earth-ztf"
        gh = protected_github(unprotected={ztf})
        gh.item.side_effect = lambda repo, n: {"state": "open", "title": "t", "html_url": "u"}
        with mock.patch("factory.containers.run_agent", ok), \
             mock.patch("factory.agents.run_in_sandbox", self.fake_sandbox), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            cycle.run(self.cfg, item=ztf + "#12")
            cycle.run(self.cfg, item="dirac-institute/middle-earth-service-example#5")
        # Repos no coding agent works on aren't checked.
        checked = {c[0][0] for c in gh.branch_rules.call_args_list}
        self.assertNotIn("lincc-frameworks/middle-earth-lsdb", checked)
        self.assertIn("dirac-institute/middle-earth-gadget-factory", checked)
        # The unprotected repo gets no session; the other one does.
        self.assertEqual(self.sandboxed, [("middle-earth-service-example", "coder-1")])
        needs = [c[0][1] for c in post.call_args_list if "needs you" in c[0][1]]
        self.assertEqual(len(needs), 1)
        self.assertIn(ztf, needs[0])
        self.assertIn("pull_request", needs[0])

        # Protected now: said once, and it's worked on again.
        gh.branch_rules.side_effect = protected_github().branch_rules.side_effect
        with mock.patch("factory.containers.run_agent", ok), \
             mock.patch("factory.agents.run_in_sandbox", self.fake_sandbox), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            cycle.run(self.cfg, item=ztf + "#12")
        self.assertEqual(self.sandboxed[-1], ("middle-earth-ztf", "coder-1"))
        texts = [c[0][1] for c in post.call_args_list]
        self.assertEqual(len([t for t in texts if "protected again" in t]), 1)
        self.assertFalse([t for t in texts if "needs you" in t])

    def test_unusable_refreshed_login_is_not_saved(self):
        def broken(cfg, *, transcript, state_dir, **kw):
            (state_dir[0] / ".credentials.json").write_text("{}")
            transcript.write_text(RESULT.format(json.dumps("OK")))
            return 0
        before = (self.cfg.secrets_dir / "claude-credentials.json").read_text()
        with mock.patch("factory.containers.run_agent", broken), \
             mock.patch("factory.cycle.GitHub"), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post"):
            cycle.run(self.cfg, "login-check")
        self.assertEqual((self.cfg.secrets_dir / "claude-credentials.json").read_text(), before)



class TestUsage(unittest.TestCase):
    """factory/usage.py's arithmetic, and the provider's endpoint call."""

    def test_used_within_one_window(self):
        a, b = plan_reading(10, 20), plan_reading(35, 24, five_reset="2026-12-05T06:00:00.9+00:00")
        self.assertEqual(usage.used([a, b]), 25)
        self.assertEqual(usage.used([a, b], "seven_day"), 4)

    def test_used_across_a_window_reset(self):
        # 80% -> the window resets -> 10%: 10 points used, not -70.
        a = plan_reading(80, 20, five_reset="2026-12-05T01:00:00+00:00")
        b = plan_reading(10, 21, five_reset="2026-12-05T06:00:00+00:00")
        self.assertEqual(usage.used([a, b]), 10)
        # A window not open yet (0%, no reset time) that opens.
        closed = plan_reading(0, 20, five_reset=None)
        self.assertEqual(usage.used([closed, b]), 10)
        self.assertEqual(usage.used([]), 0)

    def test_need_uses_recent_sessions_of_the_kind(self):
        hist = [{"kind": "coder", "five_hour_used": 30, "week_used": 2}] + \
               [{"kind": "coder", "five_hour_used": 5, "week_used": 1}] * usage.HISTORY + \
               [{"kind": "prioritizer", "five_hour_used": 50, "week_used": 9},
                {"kind": "coder", "label": "no readings"}]
        self.assertEqual(usage.need(hist, "coder"), (5, 1, usage.HISTORY))
        self.assertEqual(usage.need(hist, "prioritizer"), (50, 9, 1))
        self.assertEqual(usage.need([], "coder"), (*usage.DEFAULT_NEED["coder"], 0))

    def test_parse_usage(self):
        from factory.providers.claude_code import parse_usage
        got = parse_usage({"five_hour": {"utilization": 12.5, "resets_at": "t5"},
                           "seven_day": None, "extra_usage": {}})
        self.assertEqual(got, {"five_hour": 12.5, "five_hour_resets_at": "t5",
                               "seven_day": 0.0, "seven_day_resets_at": None})
        for bad in [{}, {"five_hour": {}}, [],
                    {"five_hour": {"utilization": "x"}, "seven_day": {}}]:
            with self.assertRaises(RuntimeError):
                parse_usage(bad)

    def test_endpoint_call(self):
        import io
        from factory.providers.claude_code import USAGE_URL, ClaudeCode
        from factory.secrets import Secrets
        fresh = json.loads(login("tok"))
        fresh["claudeAiOauth"]["expiresAt"] = 4102444800000
        secrets = Secrets({"claude-credentials.json": json.dumps(fresh)}, {})
        reply = io.BytesIO(json.dumps({"five_hour": {"utilization": 7, "resets_at": "t"},
                                       "seven_day": {"utilization": 3, "resets_at": "w"}}).encode())
        with mock.patch("urllib.request.urlopen", return_value=reply) as urlopen:
            got = ClaudeCode("1").plan_usage(secrets)
        req = urlopen.call_args[0][0]
        self.assertEqual(req.full_url, USAGE_URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer tok")
        self.assertEqual((got["five_hour"], got["seven_day"]), (7.0, 3.0))
        # An expired access token isn't used (only Claude Code refreshes it).
        expired = Secrets({"claude-credentials.json": login("old")}, {})
        with mock.patch("urllib.request.urlopen") as urlopen, \
                self.assertRaisesRegex(RuntimeError, "expired"):
            ClaudeCode("1").plan_usage(expired)
        urlopen.assert_not_called()


class TestAccounting(unittest.TestCase):
    """factory/accounting.py's table, and the provider's session numbers."""

    def test_actuals_table(self):
        def s(size, minutes, cost, five, result="worked", kind="coder"):
            return {"kind": kind, "size": size, "minutes": minutes, "cost_usd": cost,
                    "five_hour_used": five, "result": result}
        runs = [{"sessions": [s("M", 50, 9.0, 20), s("S", 10, 1.0, 3), s("", 5, 1, 1),
                              s("S", 30, 3.0, None, "needs-input"), s("L", 90, None, 40),
                              s("S", 1, 1, 1, kind="prioritizer")]},
                {"sessions": [s("M", 70, 11.0, 30, "no-result"), s("XL", 1, 1, 1)]}]
        table = accounting.actuals_table(runs)
        rows = [line for line in table.splitlines() if line.startswith("| ") and "Size" not in line]
        self.assertEqual(rows, [
            "| S | 2 | 20 (10–30) | 2.00 (1.00–3.00) | 3 | needs-input 1, worked 1 |",
            "| M | 2 | 60 (50–70) | 10.00 (9.00–11.00) | 25 (20–30) | no-result 1, worked 1 |",
            "| L | 1 | 90 | – | 40 | worked 1 |",
            "| XL | 1 | 1 | 1.00 | 1 | worked 1 |"])
        self.assertIn("Last 6 coding sessions", table)
        # Only the last n count.
        self.assertIn("| XL | 1 |", accounting.actuals_table(runs, n=1))
        self.assertNotIn("| S |", accounting.actuals_table(runs, n=1))
        self.assertIn("no sized coding sessions", accounting.actuals_table([]))

    def test_session_numbers_from_the_transcript(self):
        from factory.providers.claude_code import ClaudeCode
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.jsonl"
            path.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                        "result": "x", "num_turns": 12,
                                        "total_cost_usd": 1.25}) + "\n")
            got = ClaudeCode("1").read_result(path)
            self.assertEqual((got.turns, got.cost_usd), (12, 1.25))
            path.write_text(RESULT.format(json.dumps("x")))
            got = ClaudeCode("1").read_result(path)
            self.assertEqual((got.turns, got.cost_usd), (None, None))

    def test_tokens_and_context_from_the_transcript(self):
        from factory.providers.claude_code import ClaudeCode

        def assistant(model, fresh, read, write, parent=None):
            return {"type": "assistant", "parent_tool_use_id": parent,
                    "message": {"model": model, "usage": {
                        "input_tokens": fresh, "cache_read_input_tokens": read,
                        "cache_creation_input_tokens": write, "output_tokens": 50}}}
        events = [
            {"type": "system", "subtype": "init"},
            assistant("claude-x", 5, 0, 20_000),         # the prompt: 20k
            assistant("claude-x", 5, 20_000, 60_000),    # 80k
            assistant("claude-x", 5, 0, 300_000, "toolu_1"),  # a subagent's: not ours
            assistant("claude-x", 5, 120_000, 30_000),   # the peak: 150k
            {"type": "system", "subtype": "compact_boundary"},
            assistant("claude-x", 5, 10_000, 5_000),
            {"type": "result", "subtype": "success", "is_error": False, "result": "x",
             "num_turns": 4, "total_cost_usd": 2.0, "duration_api_ms": 90_000,
             "usage": {"input_tokens": 20, "output_tokens": 200,
                       "cache_read_input_tokens": 150_000, "cache_creation_input_tokens": 415_000},
             "modelUsage": {
                 "claude-x": {"inputTokens": 15, "outputTokens": 150,
                              "cacheReadInputTokens": 150_000,
                              "cacheCreationInputTokens": 115_000,
                              "costUSD": 1.5, "contextWindow": 200_000},
                 "claude-small": {"inputTokens": 5, "outputTokens": 50, "costUSD": 0.5,
                                  "contextWindow": 200_000}}},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.jsonl"
            path.write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n")
            got = ClaudeCode("1").read_result(path)
        self.assertTrue(got.ok)
        self.assertEqual(got.api_minutes, 1.5)
        self.assertEqual(got.tokens, {"input": 20, "output": 200, "cache_read": 150_000,
                                      "cache_write": 415_000})
        self.assertEqual(got.models["claude-small"], {"input": 5, "output": 50, "cache_read": 0,
                                                      "cache_write": 0, "cost_usd": 0.5})
        self.assertEqual(got.context, {"first": 20_005, "peak": 150_005, "window": 200_000,
                                       "compactions": 1})

    def test_kinds_table(self):
        def s(kind, label, minutes, total, first, peak, model="m"):
            return {"kind": kind, "label": label, "minutes": minutes, "api_minutes": minutes / 2,
                    "tokens": {"input": 0, "output": 1000, "cache_read": total - 1000,
                               "cache_write": 0},
                    "models": {model: {"input": 0, "output": 1000, "cache_read": total - 1000,
                                       "cache_write": 0, "cost_usd": 1.0}},
                    "context_first": first, "context_peak": peak, "compactions": 0,
                    "cost_usd": 1.0}
        runs = [{"sessions": [s("prioritizer", "prioritizer-opening", 10, 2_000_000, 60_000, 150_000),
                              s("coder", "coder-1", 40, 5_000_000, 20_000, 120_000),
                              s("prioritizer", "prioritizer-closing", 4, 500_000, 50_000, 80_000)]},
                {"sessions": [s("prioritizer", "prioritizer-opening", 20, 4_000_000, 70_000, 190_000,
                                model="small"),
                              # An old record, from before #44: no tokens.
                              {"kind": "coder", "label": "coder-1", "minutes": 60}]}]
        table = accounting.kinds_table(runs)
        rows = {line.split(" | ")[0]: line for line in table.splitlines() if line.startswith("| ")}
        self.assertEqual(rows["| prioritizer-opening"],
                         "| prioritizer-opening | 2 | 15 (10–20) | 8 (5–10) | 3.0M (2.0M–4.0M) | "
                         "3.0M (2.0M–4.0M) | 1k | 65k (60k–70k) | 170k (150k–190k) | 0 | 1.00 |")
        self.assertEqual(rows["| coder"],
                         "| coder | 2 | 50 (40–60) | 20 | 5.0M | 5.0M | 1k | 20k | 120k | 0 | 1.00 |")
        self.assertIn("| prioritizer-closing | 1 |", table)
        self.assertEqual(rows["| m"], "| m | 0 | 7.5M | 0 | 3k | 3.00 |")
        self.assertEqual(rows["| small"], "| small | 0 | 4.0M | 0 | 1k | 1.00 |")
        self.assertIn("no sessions recorded", accounting.kinds_table([]))


class TestWatch(unittest.TestCase):
    """watch.wait with real (tiny) child processes in place of agent sessions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.transcript = Path(self.tmp.name) / "t.jsonl"
        self.stopped = 0

    def tearDown(self):
        self.tmp.cleanup()

    def run_child(self, code, **limits):
        """Run python code with stdout to the transcript, as a session is run."""
        with open(self.transcript, "wb") as out:
            proc = subprocess.Popen([sys.executable, "-u", "-c", code], stdout=out)

            def stop():
                self.stopped += 1
                proc.kill()
            return watch.wait(proc, self.transcript, stop=stop, poll_s=0.05, **limits)

    def test_finished_session_returns_its_status(self):
        self.assertEqual(self.run_child("print('hi'); raise SystemExit(3)",
                                        timeout_s=30, idle_s=10), 3)
        self.assertEqual(self.stopped, 0)

    def test_quiet_session_is_stopped_as_idle(self):
        self.assertEqual(self.run_child("import time; print('start'); time.sleep(30)",
                                        timeout_s=30, idle_s=0.5), watch.IDLE)
        self.assertEqual(self.stopped, 1)

    def test_session_still_writing_is_not_idle(self):
        # Output every 0.1s for 1.5s: never quiet for the 0.5s idle limit.
        code = "import time\nfor i in range(15):\n    print(i); time.sleep(0.1)"
        self.assertEqual(self.run_child(code, timeout_s=30, idle_s=0.5), 0)
        self.assertEqual(self.stopped, 0)

    def test_busy_session_hits_the_time_limit(self):
        code = "import time\nwhile True:\n    print('x'); time.sleep(0.05)"
        self.assertEqual(self.run_child(code, timeout_s=0.5, idle_s=10), watch.TIMEOUT)
        self.assertEqual(self.stopped, 1)

    def test_idle_check_off(self):
        self.assertEqual(self.run_child("import time; time.sleep(0.5)", timeout_s=30, idle_s=0), 0)


class TestRulesetCheck(unittest.TestCase):
    """What counts as a protected default branch."""
    REPO = "o/r"

    def test_full_ruleset_passes(self):
        self.assertEqual(cycle.ruleset_problem(protected_github(), self.REPO), "")

    def test_missing_rule_fails(self):
        gh = protected_github()
        gh.branch_rules.side_effect = lambda repo, branch: [
            {"type": "deletion", "ruleset_id": 7}, {"type": "pull_request", "ruleset_id": 7}]
        problem = cycle.ruleset_problem(gh, self.REPO)
        self.assertIn("non_fast_forward", problem)
        self.assertNotIn("deletion", problem)

    def test_ruleset_the_token_can_bypass_fails(self):
        self.assertIn("pull_request", cycle.ruleset_problem(protected_github(bypass="always"), self.REPO))
        self.assertEqual(cycle.ruleset_problem(protected_github(bypass="pull_requests_only"),
                                               self.REPO), "")

    def test_api_error_fails(self):
        gh = protected_github()
        gh.branch_rules.side_effect = cycle.GitHubError("GET ...: HTTP 403")
        self.assertIn("couldn't check", cycle.ruleset_problem(gh, self.REPO))

    def test_other_default_branch_is_checked(self):
        gh = protected_github()
        gh.default_branch.return_value = "trunk"
        cycle.ruleset_problem(gh, self.REPO)
        gh.branch_rules.assert_called_once_with(self.REPO, "trunk")


class TestPolicyCheck(Base):
    """Factory PRs that change the policy, or the code enforcing it, are flagged."""

    def pr(self, n, updated, sha):
        return {"number": n, "updated_at": updated, "head": {"sha": sha},
                "html_url": f"https://github.com/o/factory/pull/{n}"}

    def check(self, gh):
        ctx = cycle.new_context(self.cfg, self.cfg.state("runs", "t"))
        with mock.patch("factory.notify.post") as post:
            cycle.check_policy_files(ctx, gh, "o/factory", "2026-12-04T10:00:00Z")
        return post

    def test_flags_protected_and_guardrail_files(self):
        gh = mock.MagicMock()
        gh.open_pulls.return_value = [self.pr(7, "2026-12-04T10:05:00Z", "abc"),
                                      self.pr(6, "2026-12-04T10:01:00Z", "def"),
                                      self.pr(5, "2026-12-03T00:00:00Z", "old")]
        files = {7: ["config/autonomy.toml", "factory/providers/claude_code.py", "README.md"],
                 6: ["prompts/coder.md"], 5: ["config/autonomy.toml"]}
        gh.pull_files.side_effect = lambda repo, n: files[n]
        gh.comments.return_value = []
        post = self.check(gh)
        # #7 changes the policy: comment, Blocked, Slack. #6 touches nothing
        # guarded. #5 wasn't updated in this session.
        gh.comment.assert_called_once()
        repo, n, body = gh.comment.call_args[0]
        self.assertEqual(n, 7)
        self.assertIn("may not change", body)
        self.assertIn("`factory/providers/claude_code.py`", body)
        gh.add_labels.assert_called_once_with("o/factory", 7, ["Blocked"])
        post.assert_called_once()
        self.assertNotIn(5, [c[0][1] for c in gh.pull_files.call_args_list])

        # Once per head commit: the same commit isn't flagged twice.
        gh.comment.reset_mock()
        gh.comments.return_value = [{"body": body}]
        self.check(gh)
        gh.comment.assert_not_called()

    def test_guardrail_code_alone_is_flagged_without_blocking(self):
        gh = mock.MagicMock()
        gh.open_pulls.return_value = [self.pr(8, "2026-12-04T11:00:00Z", "x")]
        gh.pull_files.return_value = ["images/agent/agent-entry.py"]
        gh.comments.return_value = []
        post = self.check(gh)
        self.assertIn("Touches guardrails", gh.comment.call_args[0][2])
        gh.add_labels.assert_not_called()
        post.assert_not_called()


# The prioritizer's ranking in the run tests: (ref, note), best first.
QUEUE = [("dirac-institute/middle-earth-ztf#12", "first"),
         ("lincc-frameworks/middle-earth-lsdb#3", "no workspace, must be skipped"),
         ("dirac-institute/middle-earth-service-example#5", "second"),
         ("dirac-institute/middle-earth-gadget-factory#9", "third, in a container"),
         ("dirac-institute/middle-earth-postgres#10", "fourth, generic VM")]


class FakeProject:
    """An in-memory kanban board with board.Project's methods.

    cards are in board order; open_items is {repo: [(content id, ref)]}.
    """
    STATUSES = ["Backlog", "Triage", "Ready", "Blocked", "In progress", "Needs review", "Done"]
    SIZES = ["XS", "S", "M", "L", "XL"]

    def __init__(self, cards=(), open_items=None):
        self.cards = [board.Card(*c) if isinstance(c, tuple) else c for c in cards]
        self.items = open_items or {}
        self.calls = []

    def options(self, field):
        names = self.STATUSES if field == board.STATUS else self.SIZES
        return {n.lower(): n for n in names}

    def load(self):
        return [board.Card(**vars(c)) for c in self.cards]

    def open_items(self, repo):
        if repo not in self.items:
            raise cycle.GitHubError(f"can't read {repo}")
        return self.items[repo]

    def add(self, content_id):
        ref = next(r for items in self.items.values() for i, r in items if i == content_id)
        self.cards.insert(0, board.Card("item-" + content_id, ref, "OPEN", "", ""))
        self.calls.append(("add", ref))
        return "item-" + content_id

    def card(self, ref):
        return next(c for c in self.cards if c.ref == ref)

    def set(self, item_id, field, value):
        c = next(c for c in self.cards if c.id == item_id)
        self.calls.append(("set", c.ref, field, value))
        if field == board.STATUS:
            c.status = value
        else:
            c.size = value

    def move(self, item_id, after_id):
        c = next(c for c in self.cards if c.id == item_id)
        self.calls.append(("move", c.ref))
        self.cards.remove(c)
        at = 0 if after_id is None else [x.id for x in self.cards].index(after_id) + 1
        self.cards.insert(at, c)

    def drag(self, ref, status=None, top=False):
        """The maintainer moves a card by hand."""
        c = self.card(ref)
        if status:
            c.status = status
        if top:
            self.cards.remove(c)
            self.cards.insert(0, c)

    def column(self, status):
        return [c.ref for c in self.cards if c.status == status and c.state == "OPEN"]


def card(n, status, size="", state="OPEN", repo="o/r"):
    return board.Card(f"i{n}", f"{repo}#{n}", state, status, size)


class TestBoard(Base):
    """The kanban board: sync, the prioritizer's board.json, the maintainer's moves."""

    def setUp(self):
        super().setUp()
        self.state = self.cfg.state()

    def pass_(self, project, wanted):
        """One prioritizer pass's worth of board work, as cycle does it."""
        overrides = board.update_overrides(self.state, project.load())
        cards = project.load()
        p = board.plan(cards, wanted, overrides, project.options(board.STATUS),
                       project.options(board.SIZE))
        board.apply(project, cards, p)
        board.save_snapshot(self.state, project.load())
        return overrides, p

    def test_sync_adds_missing_items_to_triage(self):
        project = FakeProject([card(1, "Backlog")],
                              {"o/r": [("c1", "o/r#1"), ("c2", "o/r#2")], "o/s": [("c3", "o/s#7")]})
        added = board.sync(project, ["o/r", "o/s", "o/unreadable"])
        self.assertEqual(added, ["o/r#2", "o/s#7"])
        self.assertEqual(project.card("o/r#2").status, "Triage")
        self.assertEqual(project.card("o/r#1").status, "Backlog")     # left alone
        project.calls.clear()
        self.assertEqual(board.sync(project, ["o/r", "o/s"]), [])
        self.assertEqual(project.calls, [])

    def test_prioritizer_sets_status_size_and_ready_order(self):
        project = FakeProject([card(1, "Triage"), card(2, "Triage"), card(3, "Ready", "S"),
                               card(4, "Backlog"), card(5, "Done", state="CLOSED"),
                               card(6, "Needs review")])
        wanted = [{"ref": "o/r#2", "status": "ready", "size": "M"},
                  {"ref": "o/r#3", "status": "Ready"},
                  {"ref": "O/R#1", "status": "Needs Review", "size": "XS"},
                  {"ref": "o/r#4", "status": "Ready"},           # Backlog: the maintainer's
                  {"ref": "o/r#6", "status": "Done"},            # never set by the factory
                  {"ref": "o/r#9", "status": "Ready"}]           # not on the board
        _, p = self.pass_(project, wanted)
        self.assertEqual(project.column("Ready"), ["o/r#2", "o/r#3"])
        self.assertEqual(project.card("o/r#2").size, "M")
        self.assertEqual(project.card("o/r#1").status, "Needs review")
        self.assertEqual(project.card("o/r#4").status, "Backlog")
        self.assertEqual(project.card("o/r#6").status, "Needs review")
        self.assertEqual(len(p.skipped), 3)
        self.assertFalse([c for c in project.calls if c[0] == "set" and c[3] in ("Done", "Backlog")])

        # The same wishes again: nothing to do.
        project.calls.clear()
        self.pass_(project, wanted)
        self.assertEqual(project.calls, [])

    def test_only_cards_out_of_order_are_moved(self):
        project = FakeProject([card(n, "Ready") for n in (1, 2, 3, 4, 5)])
        self.pass_(project, [{"ref": f"o/r#{n}", "status": "Ready"} for n in (1, 2, 5, 3, 4)])
        self.assertEqual(project.column("Ready"), ["o/r#1", "o/r#2", "o/r#5", "o/r#3", "o/r#4"])
        self.assertEqual([c for c in project.calls if c[0] == "move"], [("move", "o/r#5")])

    def test_maintainer_moves_are_kept(self):
        project = FakeProject([card(1, "Ready"), card(2, "Ready"), card(3, "Ready"),
                               card(4, "Triage"), card(5, "Blocked")])
        ranking = [{"ref": f"o/r#{n}", "status": "Ready"} for n in (1, 2, 3)] + \
                  [{"ref": "o/r#4", "status": "Triage"}, {"ref": "o/r#5", "status": "Blocked"}]
        self.pass_(project, ranking)

        # By hand: #3 to the top of Ready, #2 to Blocked, #5 to Backlog, #4 sized.
        project.drag("o/r#3", top=True)
        project.drag("o/r#2", "Blocked")
        project.drag("o/r#5", "Backlog")
        project.card("o/r#4").size = "L"
        overrides, _ = self.pass_(project, ranking + [{"ref": "o/r#4", "size": "S"}])
        found = {o.ref: o for o in overrides}
        self.assertEqual(set(found), {"o/r#3", "o/r#2", "o/r#5", "o/r#4"})
        self.assertEqual(found["o/r#3"].after, "")
        self.assertIn("at the top of Ready", found["o/r#3"].describe())
        self.assertEqual(project.column("Ready"), ["o/r#3", "o/r#1"])
        self.assertEqual(project.card("o/r#2").status, "Blocked")
        self.assertEqual(project.card("o/r#5").status, "Backlog")
        self.assertEqual(project.card("o/r#4").size, "L")

        # They stick through later passes, though nothing differs from the snapshot now.
        overrides, _ = self.pass_(project, ranking)
        self.assertEqual(len(overrides), 4)
        self.assertEqual(project.column("Ready"), ["o/r#3", "o/r#1"])

        # A coding session works on #3: the prioritizer decides again.
        board.release(self.state, ["o/r#3"])
        self.pass_(project, ranking)
        self.assertEqual(project.column("Ready"), ["o/r#1", "o/r#3"])

        # #2 is closed: its override goes.
        project.card("o/r#2").state = "CLOSED"
        overrides, _ = self.pass_(project, ranking)
        self.assertNotIn("o/r#2", {o.ref for o in overrides})

    def test_card_placed_below_another_follows_it(self):
        project = FakeProject([card(n, "Ready") for n in (1, 2, 3, 4)])
        ranking = [{"ref": f"o/r#{n}", "status": "Ready"} for n in (1, 2, 3, 4)]
        self.pass_(project, ranking)
        project.cards.insert(1, project.cards.pop(3))      # #4 dragged below #1
        overrides, _ = self.pass_(project, ranking)
        self.assertEqual([(o.ref, o.after) for o in overrides], [("o/r#4", "o/r#1")])
        self.assertEqual(project.column("Ready"), ["o/r#1", "o/r#4", "o/r#2", "o/r#3"])
        # The prioritizer moves #1 down: #4 stays below it.
        self.pass_(project, [ranking[n] for n in (1, 2, 0, 3)])
        self.assertEqual(project.column("Ready"), ["o/r#2", "o/r#3", "o/r#1", "o/r#4"])

    def test_new_cards_are_not_overrides(self):
        project = FakeProject([card(1, "Ready")], {"o/r": [("c1", "o/r#1"), ("c2", "o/r#2")]})
        self.pass_(project, [])
        board.sync(project, ["o/r"])                      # #2 arrives in Triage
        overrides, _ = self.pass_(project, [{"ref": "o/r#1", "status": "Needs review"}])
        self.assertEqual(overrides, [])
        self.assertEqual(project.card("o/r#1").status, "Needs review")

    def test_moving_a_card_to_triage_means_judge_it_again(self):
        project = FakeProject([card(1, "Ready"), card(2, "Triage")])
        self.pass_(project, [])
        project.card("o/r#2").status = "Blocked"          # the maintainer parks it
        overrides, _ = self.pass_(project, [])
        self.assertEqual([o.status for o in overrides], ["Blocked"])
        # Later they unblock it by moving it back to Triage: no override, and
        # the old one ends, so the prioritizer can rank it into Ready.
        project.card("o/r#2").status = "Triage"
        overrides, _ = self.pass_(project, [{"ref": "o/r#2", "status": "Ready"}])
        self.assertEqual(overrides, [])
        self.assertEqual(project.card("o/r#2").status, "Ready")

    def test_in_progress_is_the_controllers(self):
        project = FakeProject([card(1, "Ready"), card(2, "Ready"), card(3, "Triage")])
        self.pass_(project, [])
        # The prioritizer can't put a card in In progress.
        _, p = self.pass_(project, [{"ref": "o/r#3", "status": "In progress"}])
        self.assertEqual(project.card("o/r#3").status, "Triage")
        self.assertEqual(len(p.skipped), 1)
        # The controller's own moves, recorded, aren't overrides...
        project.set("i1", board.STATUS, "In progress")
        board.record_move(self.state, project.card("o/r#1"), "In progress")
        project.set("i1", board.STATUS, "Ready")
        board.record_move(self.state, project.card("o/r#1"), "Ready")
        project.set("i2", board.STATUS, "In progress")
        board.record_move(self.state, project.card("o/r#2"), "In progress")
        # ...but the maintainer's are, In progress included.
        project.drag("o/r#3", "In progress")
        overrides, _ = self.pass_(project, [{"ref": "o/r#2", "status": "Ready"},
                                            {"ref": "o/r#3", "status": "Ready"}])
        self.assertEqual([(o.ref, o.status) for o in overrides], [("o/r#3", "In progress")])
        self.assertEqual(project.column("Ready"), ["o/r#2", "o/r#1"])
        self.assertEqual(project.card("o/r#3").status, "In progress")

    def test_result_column(self):
        rc = board.result_column
        self.assertEqual(rc("worked", set(), True), "Needs review")
        self.assertEqual(rc("worked", {"blocked"}, True), "Blocked")
        self.assertEqual(rc("worked", set(), False), "Ready")
        self.assertEqual(rc("worked", {"needs review"}, False), "Needs review")
        self.assertEqual(rc("needs-input", {"needs review"}, False), "Needs review")
        self.assertEqual(rc("needs-input", set(), True), "Blocked")
        self.assertEqual(rc("nothing-to-do", set(), False), "Triage")
        self.assertEqual(rc("nothing-to-do", {"blocked"}, False), "Blocked")
        for failed in ("blocked", "timeout", "idle", "no-result", "sandbox-failed"):
            self.assertEqual(rc(failed, {"blocked"}, True), "Ready")

    def test_notes(self):
        board.save_notes(self.state, [{"ref": "O/R#1", "note": " why "}, {"ref": "o/r#2"}])
        self.assertEqual(board.load_notes(self.state), {"o/r#1": "why"})
        self.assertIn("- o/r#1 (size S): why",
                      board.describe([card(1, "Ready", "S")], ["Ready"], board.load_notes(self.state)))

    def test_first_pass_has_no_overrides(self):
        project = FakeProject([card(1, "Blocked")])
        overrides, _ = self.pass_(project, [])
        self.assertEqual(overrides, [])

    def test_describe(self):
        text = board.describe([card(1, "Ready", "S"), card(2, "Backlog"), card(3, "Done", state="CLOSED")],
                              FakeProject.STATUSES)
        self.assertIn("**Ready** (1) (top = rank 1)\n- o/r#1 (size S)", text)
        self.assertNotIn("o/r#3", text)

    def test_parse_wanted(self):
        self.assertEqual(board.parse_wanted('{"items": [{"ref": "o/r#1"}, 3, {"x": 1}]}'),
                         [{"ref": "o/r#1"}])
        with self.assertRaises(board.BoardError):
            board.parse_wanted('[]')


class TestProjectGraphQL(unittest.TestCase):
    """board.Project reading GitHub's GraphQL replies (canned here)."""

    FIELDS = {"organization": {"projectV2": {"id": "P", "fields": {"nodes": [
        {"id": "F1", "name": "Status", "options": [{"id": "o1", "name": "Ready"},
                                                   {"id": "o2", "name": "Needs review"}]},
        {"id": "F2", "name": "Size", "options": [{"id": "s1", "name": "S"}]},
        {}]}}}}

    def gh(self, *replies):
        gh = mock.MagicMock()
        gh.graphql.side_effect = [self.FIELDS, *replies]
        return gh

    @staticmethod
    def page(key, nodes, more=False, where="repository"):
        conn = {key: {"pageInfo": {"hasNextPage": more, "endCursor": "c"}, "nodes": nodes}}
        return {"organization": {"projectV2": conn}} if where == "project" else {"repository": conn}

    def test_load_reads_cards_in_order(self):
        issue = {"number": 3, "state": "OPEN", "repository": {"nameWithOwner": "o/r"}}
        gh = self.gh(
            self.page("items", [{"id": "a", "status": {"name": "Ready"}, "size": None, "content": issue},
                                {"id": "draft", "content": {}}], more=True, where="project"),
            self.page("items", [{"id": "b", "isArchived": True, "content": issue},
                                {"id": "c", "status": None, "size": {"name": "S"},
                                 "content": dict(issue, number=4, state="MERGED")}], where="project"))
        project = board.Project(gh, "o", 7)
        self.assertEqual(project.options("Status"), {"ready": "Ready", "needs review": "Needs review"})
        cards = project.load()
        self.assertEqual(cards, [board.Card("a", "o/r#3", "OPEN", "Ready", ""),
                                 board.Card("c", "o/r#4", "MERGED", "", "S")])
        self.assertEqual(gh.graphql.call_args_list[2][0][1]["cursor"], "c")

    def test_open_items_are_issues_only(self):
        gh = self.gh(self.page("issues", [{"id": "I1", "number": 1}, {"id": "I5", "number": 5}]))
        self.assertEqual(board.Project(gh, "o", 7).open_items("o/r"),
                         [("I1", "o/r#1"), ("I5", "o/r#5")])
        # One query per page of issues; PRs are never asked for.
        self.assertTrue(all("pullRequests" not in c[0][0] for c in gh.graphql.call_args_list[1:]))

    def test_set_looks_options_up_by_name(self):
        gh = self.gh({})
        board.Project(gh, "o", 7).set("item", "Status", "needs REVIEW")
        self.assertEqual(gh.graphql.call_args[0][1],
                         {"project": "P", "item": "item", "field": "F1", "option": "o2"})

    def test_missing_project_or_field(self):
        gh = mock.MagicMock()
        gh.graphql.return_value = {"organization": {"projectV2": None}}
        with self.assertRaises(board.BoardError):
            board.Project(gh, "o", 7)
        gh.graphql.return_value = {"organization": {"projectV2": {"id": "P", "fields": {"nodes": []}}}}
        with self.assertRaises(board.BoardError):
            board.Project(gh, "o", 7)


class TestBoardSync(Base):
    def test_scheduled_sync(self):
        self.cfg.project = 7
        project = FakeProject([], {r.github: [] for r in self.cfg.repos})
        project.items[self.cfg.repos[0].github] = [("x", self.cfg.repos[0].github + "#1")]
        with mock.patch("factory.cycle.open_project", return_value=project), \
             mock.patch("factory.cycle.GitHub"):
            cycle.board_sync(self.cfg)
            self.assertEqual(project.column("Triage"), [self.cfg.repos[0].github + "#1"])
            # Not while a run holds the lock.
            with cycle.run_lock(self.cfg):
                project.items[self.cfg.repos[0].github].append(("y", self.cfg.repos[0].github + "#2"))
                cycle.board_sync(self.cfg)
            self.assertEqual(len(project.cards), 1)


if __name__ == "__main__":
    unittest.main()


class TestDependencies(Base):
    """A Ready card whose issue is blocked by open work isn't started."""

    def test_open_blockers_are_listed(self):
        from factory.github import GitHub
        gh = GitHub("t")
        reply = {"repository": {"issue": {"blockedBy": {"nodes": [
            {"number": 6, "state": "OPEN", "repository": {"nameWithOwner": "o/f"}},
            {"number": 4, "state": "CLOSED", "repository": {"nameWithOwner": "o/f"}}]}}}}
        with mock.patch.object(GitHub, "graphql", return_value=reply):
            self.assertEqual(gh.open_blockers("o/f", 13), ["o/f#6"])

    def test_blocked_item_is_worked_and_the_coder_told(self):
        """Blocked-by links inform the coder; the prioritizer decides."""
        entries = [workqueue.Entry("dirac-institute/middle-earth-ztf", 12, "stack on o/f#6's PR")]
        gh = mock.MagicMock()
        gh.item.side_effect = lambda repo, n: {"state": "open", "title": "t", "html_url": "u"}
        gh.open_blockers.return_value = ["o/f#6"]
        ctx = cycle.new_context(self.cfg, self.cfg.state("runs", "t"))
        ctx.unprotected = set()
        prompts_seen = []

        def sandbox(ctx, agent, *, label, prompt, repo, extra_env=None):
            prompts_seen.append(prompt)
            return agents.Outcome(SessionResult(True, "FACTORY_RESULT: worked", False), "worked",
                                  ctx.run_dir / f"{label}.jsonl")
        self.cfg.max_coding_sessions = 1
        with mock.patch("factory.agents.run_in_sandbox", sandbox):
            results = cycle.code(ctx, gh, None, lambda: entries, reserve_minutes=0)
        self.assertEqual([e.number for e, *_ in results], [12])
        self.assertIn("**o/f#6**", prompts_seen[0])
