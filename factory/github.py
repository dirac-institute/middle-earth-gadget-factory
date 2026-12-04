"""The few GitHub API calls the controller itself makes.

Agents use `gh` directly; the controller only checks the token, looks up
what a queue entry is, and publishes the queue and run summaries. Plain
urllib, so the controller needs no extra packages.
"""
from __future__ import annotations

import json
import urllib.error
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

    def whoami(self) -> str:
        return self._call("GET", "/user")["login"]

    def item(self, repo: str, number: int) -> dict:
        """An issue or PR. PRs have a "pull_request" key; both have "state"."""
        return self._call("GET", f"/repos/{repo}/issues/{number}")

    def set_issue_body(self, repo: str, number: int, body: str) -> None:
        self._call("PATCH", f"/repos/{repo}/issues/{number}", {"body": body})

    def comment(self, repo: str, number: int, body: str) -> None:
        self._call("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})


def split_ref(ref: str) -> tuple[str, int]:
    """'owner/repo#12' -> ('owner/repo', 12)."""
    repo, _, num = ref.partition("#")
    if not repo or not num.isdigit():
        raise ValueError(f"not an owner/repo#N reference: {ref!r}")
    return repo, int(num)
