"""The few GitHub API calls the controller itself makes.

Agents use `gh` directly; the controller only checks the token and each
repo's branch rules, looks up what a queue entry is, comments each
session's result on its item, checks factory PRs against the policy
(cycle.check_policy_files), and writes the kanban board (board.py, through
graphql()). Plain urllib, so the controller needs no extra
packages.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, token: str):
        self.token = token

    def _call(self, method: str, path: str, body: dict | None = None):
        req = urllib.request.Request(
            API + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "gadget-factory",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise GitHubError(f"{method} {path}: HTTP {e.code} {e.read()[:300]!r}") from e
        except urllib.error.URLError as e:
            raise GitHubError(f"{method} {path}: {e.reason}") from e

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        """A GraphQL query or mutation; returns its "data". Errors raise GitHubError."""
        reply = self._call("POST", "/graphql", {"query": query, "variables": variables or {}})
        if reply.get("errors"):
            messages = "; ".join(e.get("message", "?") for e in reply["errors"])
            raise GitHubError(f"GraphQL: {messages[:300]}")
        return reply["data"]

    def whoami(self) -> str:
        return self._call("GET", "/user")["login"]

    def item(self, repo: str, number: int) -> dict:
        """An issue or PR. PRs have a "pull_request" key; both have "state"."""
        return self._call("GET", f"/repos/{repo}/issues/{number}")

    def open_blockers(self, repo: str, number: int) -> list[str]:
        """owner/repo#N of the open issues this issue is "blocked by" (GitHub's
        issue dependencies). Empty for a PR, or an issue with none."""
        owner, name = repo.split("/")
        data = self.graphql(
            """query($o: String!, $n: String!, $i: Int!) { repository(owner: $o, name: $n) {
                 issue(number: $i) { blockedBy(first: 50) {
                   nodes { number state repository { nameWithOwner } } } } } }""",
            {"o": owner, "n": name, "i": number})
        issue = (data.get("repository") or {}).get("issue") or {}
        return [f"{b['repository']['nameWithOwner']}#{b['number']}"
                for b in (issue.get("blockedBy") or {}).get("nodes", []) if b["state"] == "OPEN"]

    def set_issue_body(self, repo: str, number: int, body: str) -> None:
        self._call("PATCH", f"/repos/{repo}/issues/{number}", {"body": body})

    def comment(self, repo: str, number: int, body: str) -> None:
        self._call("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})

    def comments(self, repo: str, number: int) -> list[dict]:
        """The latest 100 comments on an issue or PR, oldest first."""
        return self._call("GET", f"/repos/{repo}/issues/{number}/comments?per_page=100")

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self._call("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": labels})

    def open_pulls(self, repo: str) -> list[dict]:
        """Open PRs, most recently updated first (up to 100)."""
        return self._call("GET", f"/repos/{repo}/pulls?state=open&sort=updated"
                                 "&direction=desc&per_page=100")

    def default_branch(self, repo: str) -> str:
        return self._call("GET", f"/repos/{repo}")["default_branch"]

    def branch_rules(self, repo: str, branch: str) -> list[dict]:
        """The active ruleset rules that apply to a branch (up to 100).

        Each is {"type": ..., "ruleset_id": ..., ...}. Needs only Metadata: read.
        """
        return self._call("GET", f"/repos/{repo}/rules/branches/"
                                 f"{urllib.parse.quote(branch, safe='')}?per_page=100")

    def ruleset(self, repo: str, ruleset_id: int) -> dict:
        """One ruleset, including "current_user_can_bypass" for the token's user."""
        return self._call("GET", f"/repos/{repo}/rulesets/{ruleset_id}")

    def pull_files(self, repo: str, number: int) -> list[str]:
        """Paths a PR changes (up to 300, GitHub's limit for this call)."""
        names = []
        for page in (1, 2, 3):
            batch = self._call("GET", f"/repos/{repo}/pulls/{number}/files"
                                      f"?per_page=100&page={page}")
            names += [f["filename"] for f in batch]
            if len(batch) < 100:
                break
        return names


def split_ref(ref: str) -> tuple[str, int]:
    """'owner/repo#12' -> ('owner/repo', 12)."""
    repo, _, num = ref.partition("#")
    if not repo or not num.isdigit():
        raise ValueError(f"not an owner/repo#N reference: {ref!r}")
    return repo, int(num)
