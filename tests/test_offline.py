"""Offline tests: the controller's logic with podman, qemu, GitHub and Slack faked.

    python3 -m unittest discover -s tests

Nothing here starts a container or VM or talks to the network, so it is
safe to run anywhere (including on the production host).
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from factory import agents, autonomy, config, cycle, prompts, scheduler, workqueue  # noqa: E402
from factory.providers.base import SessionResult  # noqa: E402

RESULT = '{{"type":"result","subtype":"success","is_error":false,"result":{}}}\n'


def login(access):
    return json.dumps({"claudeAiOauth": {"accessToken": access, "refreshToken": "r-" + access,
                                         "expiresAt": 0, "refreshTokenExpiresAt": 4102444800000}})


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

    def tearDown(self):
        self.tmp.cleanup()


class TestPieces(Base):
    def test_autonomy_is_in_every_prompt_and_settings(self):
        text = autonomy.prompt_text(self.cfg.autonomy)
        self.assertIn("never merge", text)
        self.assertIn("Bash(gh pr merge:*)", autonomy.deny_rules(self.cfg.autonomy))
        p = prompts.render(self.cfg, "coder", REPO="o/r", REPO_NAME="r", FQDN="h", ITEM_REF="o/r#1",
                           ITEM_NUMBER="1", ITEM_KIND="issue", ITEM_TITLE="@NOT_A_PLACEHOLDER@",
                           ITEM_URL="u", ITEM_NOTE="n")
        self.assertIn(text, p)
        self.assertIn("@NOT_A_PLACEHOLDER@", p)

    def test_missing_placeholder_is_an_error(self):
        with self.assertRaises(ValueError):
            prompts.render(self.cfg, "coder", REPO="o/r")

    def test_sandbox_cloud_init(self):
        import re
        for repo in [r for r in self.cfg.repos if r.sandbox]:
            text = agents.sandbox_user_data(self.cfg, repo).replace("@SSH_PUBKEY@", "ssh-ed25519 AAAA k")
            self.assertEqual(re.findall(r"@[A-Z_]+@", text), [], repo.name)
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

    def test_queue_parse(self):
        q = workqueue.parse("intro\n2. a/b#3 — cost M — later\n1. a/c#9 — cost S — first\n- a/d#1 not queued\n")
        self.assertEqual([e.ref for e in q], ["a/c#9", "a/b#3"])
        self.assertEqual(q[0].note, "cost S — first")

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
                       state_dir=None, interactive_argv=None):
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
        else:
            self.assertIn("bypassPermissions", spec["argv"])
            self.assertIn("Bash(gh pr merge:*)", spec["home_files"][".claude/settings.json"]["permissions"]["deny"])
            (run_dir / "out" / "queue.md").write_text(
                "1. dirac-institute/middle-earth-ztf#12 — cost S — first\n"
                "2. dirac-institute/middle-earth-gpu#3 — cost S — no sandbox, must be skipped\n"
                "3. dirac-institute/middle-earth-service-example#5 — cost M — second\n")
            transcript.write_text(RESULT.format(json.dumps("queued\nFACTORY_RESULT: worked")))
        return 0

    def fake_sandbox(self, ctx, agent, *, label, prompt, repo, extra_env=None):
        self.sandboxed.append((repo.name, label))
        self.assertIn("Work only on this item", prompt)
        s = SessionResult(True, "done\nFACTORY_RESULT: worked", False)
        return agents.Outcome(s, "worked", ctx.run_dir / f"{label}.jsonl")

    def test_full_run(self):
        self.sandboxed, self.calls, self.refreshes = [], [], 0
        gh = mock.MagicMock()
        gh.whoami.return_value = "someone"
        gh.item.side_effect = lambda repo, n: {"state": "open", "title": "t", "html_url": "u"}
        with mock.patch("factory.containers.run_agent", self.fake_container), \
             mock.patch("factory.agents.run_in_sandbox", self.fake_sandbox), \
             mock.patch("factory.cycle.GitHub", return_value=gh), \
             mock.patch("factory.cycle.base_image.free_gb", return_value=100.0), \
             mock.patch("factory.notify.post") as post:
            self.assertTrue(cycle.run(self.cfg))
        # The gpu repo has no sandbox, so it is skipped; order is the queue's.
        self.assertEqual(self.sandboxed, [("middle-earth-ztf", "coder-1"),
                                          ("middle-earth-service-example", "coder-2")])
        # Prioritization opens and closes the session.
        self.assertEqual(self.calls, ["factory-health-check", "factory-prioritizer-opening",
                                      "factory-prioritizer-closing"])
        self.assertEqual(gh.set_issue_body.call_count, 2)
        gh.comment.assert_called_once()
        self.assertIn("coding session(s)", post.call_args[0][1])
        # Each refreshed login was saved back, the previous one kept aside.
        secrets_dir = self.cfg.secrets_dir
        saved = json.loads((secrets_dir / "claude-credentials.json").read_text())
        self.assertEqual(saved["claudeAiOauth"]["accessToken"], "refreshed-3")
        self.assertTrue((secrets_dir / ".claude-credentials.json.prev").exists())
        self.assertEqual(os.stat(secrets_dir / "claude-credentials.json").st_mode & 0o777, 0o600)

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


if __name__ == "__main__":
    unittest.main()
