"""The kanban board: a GitHub project (Projects v2) showing all the factory's work.

The board is the source of truth for what the factory works on (factory
issues #31 and #32): coding sessions take the top of Ready, in order, and
the maintainer steers by moving cards.

Columns are the project's Status field:

    Backlog   the maintainer's: the factory never moves cards into or out of it
    Triage    open items not ranked yet (where new cards go)
    Ready     ranked: the order of the cards is the ranking
    In progress   a coding session is working on it (the controller's alone)
    Blocked, Needs review   waiting on the maintainer, as the labels of the same names
    Done      reached only by closing or merging (the project's own workflows);
              the factory never sets it, because the "Auto-close issue"
              workflow would then close the issue

The Size field is the prioritizer's cost estimate. Priority is the org's issue
field, set by the maintainer; nothing here touches it.

Who writes what:

- sync(): adds every open issue (and every PR with no open issue it closes)
  in the configured repos to Triage. Nothing else. Runs on its own schedule
  and before each prioritizer pass.
- The prioritizer writes board.json: the status and size it wants for each
  card, Ready cards in rank order. plan() and apply() turn that into GraphQL
  mutations.
- The controller moves a card to In progress when a coding session starts
  on it, and to the column its result calls for when it ends
  (result_column()). It records those moves in the snapshot (record_move()),
  so they aren't taken for the maintainer's.
- The maintainer moves cards by hand. Everything is written as their account,
  so GitHub can't tell who moved a card; instead the controller saves the
  board as it left it (the snapshot), and anything different next time is
  the maintainer's doing: an override. Overrides are kept in a state file and
  respected (the controller won't move those cards back, and Ready keeps the
  cards the maintainer placed where they put them) until the item is closed,
  the card is moved again, or a coding session works on the item.

The GraphQL lives in Project; everything else is plain logic over Card lists,
so the tests can fake Project with an in-memory board.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .github import GitHub, GitHubError

log = logging.getLogger(__name__)

STATUS, SIZE = "Status", "Size"
TRIAGE, READY, IN_PROGRESS = "Triage", "Ready", "In progress"
BLOCKED, NEEDS_REVIEW = "Blocked", "Needs review"
# Columns the factory never moves a card into or out of.
LOCKED = {"backlog", "done"}
# Columns the prioritizer may put a card in. Not In progress: that means a
# coding session is running on it, and only the controller sets it.
SETTABLE = {"triage", "ready", "blocked", "needs review"}

SNAPSHOT = "board-snapshot.json"
OVERRIDES = "board-overrides.json"
NOTES = "board-notes.json"      # the prioritizer's one-line note per card, from its last pass


class BoardError(Exception):
    pass


@dataclass
class Card:
    id: str          # the project item's node ID
    ref: str         # owner/repo#N of the issue or PR on it
    state: str       # OPEN, CLOSED or MERGED
    status: str      # its column; "" if none
    size: str        # "" if none

    @property
    def open(self) -> bool:
        return self.state == "OPEN"


# ── the GraphQL ──────────────────────────────────────────────────────────────

FIELDS_QUERY = """
query($org: String!, $number: Int!) {
  organization(login: $org) { projectV2(number: $number) {
    id
    fields(first: 50) { nodes { ... on ProjectV2SingleSelectField { id name options { id name } } } }
  } }
}"""

ITEMS_QUERY = """
query($org: String!, $number: Int!, $cursor: String) {
  organization(login: $org) { projectV2(number: $number) {
    items(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        isArchived
        status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        size: fieldValueByName(name: "Size") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        content {
          ... on Issue { number state repository { nameWithOwner } }
          ... on PullRequest { number state repository { nameWithOwner } }
        }
      }
    }
  } }
}"""

OPEN_ISSUES_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id number }
    }
  }
}"""

OPEN_PULLS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id number closingIssuesReferences(first: 10) { nodes { state } } }
    }
  }
}"""

ADD_MUTATION = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) { item { id } }
}"""

SET_MUTATION = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,
                                        value: {singleSelectOptionId: $option}}) { clientMutationId }
}"""

MOVE_MUTATION = """
mutation($project: ID!, $item: ID!, $after: ID) {
  updateProjectV2ItemPosition(input: {projectId: $project, itemId: $item, afterId: $after}) {
    clientMutationId
  }
}"""


class Project:
    """One org project, through GitHub's GraphQL API (Projects v2 has no REST API).

    Field and option IDs are looked up by name, not hard-coded: they change
    if the maintainer edits an option.
    """

    def __init__(self, gh: GitHub, org: str, number: int):
        self.gh, self.org, self.number = gh, org, number
        data = gh.graphql(FIELDS_QUERY, {"org": org, "number": number})
        project = (data.get("organization") or {}).get("projectV2")
        if not project:
            raise BoardError(f"no project {org}/{number}, or the token can't read it")
        self.id = project["id"]
        # {field name: (field ID, {option name lower case: (option ID, option name)})}
        self.fields = {f["name"]: (f["id"], {o["name"].lower(): (o["id"], o["name"])
                                             for o in f["options"]})
                       for f in project["fields"]["nodes"] if f.get("options")}
        for name in (STATUS, SIZE):
            if name not in self.fields:
                raise BoardError(f"project {org}/{number} has no single-select {name} field")

    def options(self, field: str) -> dict[str, str]:
        """{lower-case option name: option name as the board spells it}."""
        return {k: v[1] for k, v in self.fields[field][1].items()}

    def load(self) -> list[Card]:
        """Every card, in the board's order (the order Ready is ranked in)."""
        cards, cursor = [], None
        while True:
            data = self.gh.graphql(ITEMS_QUERY, {"org": self.org, "number": self.number,
                                                 "cursor": cursor})
            items = data["organization"]["projectV2"]["items"]
            for node in items["nodes"]:
                content = node.get("content") or {}
                if node.get("isArchived") or "number" not in content:
                    continue        # archived, or a draft item: not the factory's business
                ref = f"{content['repository']['nameWithOwner']}#{content['number']}"
                cards.append(Card(node["id"], ref, content["state"],
                                  (node.get("status") or {}).get("name", ""),
                                  (node.get("size") or {}).get("name", "")))
            if not items["pageInfo"]["hasNextPage"]:
                return cards
            cursor = items["pageInfo"]["endCursor"]

    def open_items(self, repo: str) -> list[tuple[str, str]]:
        """(node ID, owner/repo#N) of the repo's open issues, and of its open PRs
        that close no open issue (a PR that does shows on its issue's card)."""
        owner, name = repo.split("/")
        found = []
        for query, key in ((OPEN_ISSUES_QUERY, "issues"), (OPEN_PULLS_QUERY, "pullRequests")):
            cursor = None
            while True:
                data = self.gh.graphql(query, {"owner": owner, "name": name, "cursor": cursor})
                conn = (data.get("repository") or {}).get(key)
                if conn is None:
                    raise BoardError(f"can't read {repo}")
                for node in conn["nodes"]:
                    closes = (node.get("closingIssuesReferences") or {}).get("nodes", [])
                    if any(i.get("state") == "OPEN" for i in closes):
                        continue
                    found.append((node["id"], f"{repo}#{node['number']}"))
                if not conn["pageInfo"]["hasNextPage"]:
                    break
                cursor = conn["pageInfo"]["endCursor"]
        return found

    def add(self, content_id: str) -> str:
        data = self.gh.graphql(ADD_MUTATION, {"project": self.id, "content": content_id})
        return data["addProjectV2ItemById"]["item"]["id"]

    def set(self, item_id: str, field: str, value: str) -> None:
        field_id, options = self.fields[field]
        option_id = options[value.lower()][0]
        self.gh.graphql(SET_MUTATION, {"project": self.id, "item": item_id,
                                       "field": field_id, "option": option_id})

    def move(self, item_id: str, after_id: str | None) -> None:
        """Put a card directly after another, or at the top if after_id is None."""
        self.gh.graphql(MOVE_MUTATION, {"project": self.id, "item": item_id, "after": after_id})


# ── sync: every open item gets a card ────────────────────────────────────────

def sync(project, repos: list[str]) -> list[str]:
    """Add the repos' open items that have no card yet, to Triage. Returns their refs.

    A repo that can't be read is logged and skipped; the others go ahead.
    """
    have = {c.ref.lower() for c in project.load()}
    added = []
    for repo in repos:
        try:
            items = project.open_items(repo)
        except (GitHubError, BoardError) as e:
            log.error("board sync: skipping %s: %s", repo, e)
            continue
        for content_id, ref in items:
            if ref.lower() in have:
                continue
            item_id = project.add(content_id)
            project.set(item_id, STATUS, TRIAGE)
            have.add(ref.lower())
            added.append(ref)
    if added:
        log.info("board sync: added %s", ", ".join(added))
    return added


# ── the maintainer's moves ───────────────────────────────────────────────────

@dataclass
class Override:
    """What the maintainer set on a card by hand, which the factory keeps."""
    ref: str
    id: str
    since: str                  # when it was found (UTC, ISO 8601)
    status: str | None = None   # the column they moved it to
    after: str | None = None    # in Ready: the card ref it sits below; "" = the top
    size: str | None = None

    def describe(self) -> str:
        parts = []
        if self.status is not None:
            where = f"moved to {self.status}"
            if self.after == "":
                where += ", at the top"
            elif self.after:
                where += f", directly below {self.after}"
            parts.append(where)
        elif self.after is not None:
            parts.append("placed at the top of Ready" if self.after == ""
                         else f"placed directly below {self.after} in Ready")
        if self.size is not None:
            parts.append(f"size set to {self.size}")
        return f"- {self.ref}: {'; '.join(parts)} (by the maintainer, noticed {self.since[:10]})"


def ready(cards: list[Card]) -> list[Card]:
    return [c for c in cards if c.open and c.status.lower() == READY.lower()]


def lcs(a: list, b: list) -> set:
    """The elements of a longest common subsequence of a and b (each element
    appears at most once in each). The rest are the ones that moved."""
    table = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            table[i][j] = (table[i + 1][j + 1] + 1 if a[i] == b[j]
                           else max(table[i + 1][j], table[i][j + 1]))
    keep, i, j = set(), 0, 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            keep.add(a[i])
            i, j = i + 1, j + 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return keep


def snapshot(cards: list[Card]) -> dict:
    """The board as the factory left it: each card's column and size, the
    order of all cards, and which were in Ready."""
    return {"cards": {c.id: {"ref": c.ref, "status": c.status, "size": c.size} for c in cards},
            "order": [c.id for c in cards],
            "ready": [c.id for c in ready(cards)]}


def detect(cards: list[Card], snap: dict | None, now: str) -> list[Override]:
    """The differences between the live board and the factory's last snapshot.

    A card the factory hasn't seen before (added since by the sync, or by
    hand) counts only if it isn't in Triage, where new cards go.
    """
    if snap is None:
        return []           # nothing to compare with: the first pass
    found: dict[str, Override] = {}

    def get(c: Card) -> Override:
        return found.setdefault(c.id, Override(c.ref, c.id, now))

    for c in cards:
        if not c.open:
            continue
        before = snap["cards"].get(c.id)
        moved = c.status.lower() != TRIAGE.lower() if before is None else c.status != before["status"]
        if moved and c.status:
            get(c).status = c.status
        if before is None:
            continue
        if c.size and c.size != before["size"]:
            get(c).size = c.size

    # Order: the cards outside the longest run that kept its order were
    # dragged. Compared over the whole board, not just Ready, because the
    # other cards make it clear which moved (Ready alone going from A, B to
    # B, A could be either). Only drags within Ready, or into it, count.
    both = {c.id for c in cards} & set(snap["order"])
    was = [i for i in snap["order"] if i in both]
    now = [c.id for c in cards if c.id in both]
    dragged = both - lcs(was, now)
    live = ready(cards)
    for n, c in enumerate(live):
        if (c.id in dragged and c.id in snap["ready"]) or \
                (c.id in found and found[c.id].status is not None):
            get(c).after = live[n - 1].ref if n else ""
    return list(found.values())


def update_overrides(state_dir: Path, cards: list[Card]) -> list[Override]:
    """Find new overrides, drop stale ones, save and return the active ones."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kept = {o.id: o for o in load_overrides(state_dir)}
    for new in detect(cards, _read(state_dir / SNAPSHOT), now):
        old = kept.get(new.id)
        if old is None:
            kept[new.id] = new
            continue
        old.since = now
        if new.status is not None:
            old.status, old.after = new.status, new.after
        elif new.after is not None:
            old.after = new.after
        if new.size is not None:
            old.size = new.size

    by_id = {c.id: c for c in cards if c.open}
    active = []
    for o in kept.values():
        c = by_id.get(o.id)
        if c is None:
            continue                            # closed, or off the board
        if o.status is not None and c.status != o.status:
            o.status = o.after = None           # moved again since
        if o.after is not None and c.status.lower() != READY.lower():
            o.after = None
        if o.size is not None and c.size != o.size:
            o.size = None
        if (o.status, o.after, o.size) != (None, None, None):
            active.append(o)
    _write(state_dir / OVERRIDES, [asdict(o) for o in active])
    return active


def release(state_dir: Path, refs: list[str]) -> None:
    """Coding sessions worked on these items: the maintainer's placement of
    their cards has been acted on, so the prioritizer decides again."""
    wanted = {r.lower() for r in refs}
    left = [o for o in load_overrides(state_dir) if o.ref.lower() not in wanted]
    _write(state_dir / OVERRIDES, [asdict(o) for o in left])


def record_move(state_dir: Path, card: Card, status: str) -> None:
    """The controller moved a card (In progress and back out, around a coding
    session): note it in the snapshot, so the next pass doesn't take the move
    for the maintainer's. Only that card is touched: anything else that
    changed since the snapshot is still found."""
    snap = _read(state_dir / SNAPSHOT)
    if snap is None or card.id not in snap["cards"]:
        return
    snap["cards"][card.id]["status"] = status
    snap["ready"] = [i for i in snap["ready"] if i != card.id]
    if status.lower() == READY.lower():
        # Its place among the Ready cards follows the board's order.
        rank = {i: n for n, i in enumerate(snap["order"])}
        snap["ready"] = sorted(snap["ready"] + [card.id], key=lambda i: rank.get(i, len(rank)))
    _write(state_dir / SNAPSHOT, snap)


def load_overrides(state_dir: Path) -> list[Override]:
    return [Override(**o) for o in _read(state_dir / OVERRIDES) or []]


def save_snapshot(state_dir: Path, cards: list[Card]) -> None:
    _write(state_dir / SNAPSHOT, snapshot(cards))


def save_notes(state_dir: Path, wanted: list[dict]) -> None:
    """Keep the notes from the prioritizer's latest board.json: {ref: note}."""
    _write(state_dir / NOTES, {w["ref"].lower(): str(w["note"]).strip()
                               for w in wanted if w.get("note")})


def load_notes(state_dir: Path) -> dict[str, str]:
    """{lower-case ref: note}; empty if there are none yet."""
    return _read(state_dir / NOTES) or {}


def _read(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _write(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


# ── the prioritizer's board.json ─────────────────────────────────────────────

@dataclass
class Plan:
    fields: list[tuple[Card, str, str]]   # (card, field, new value)
    order: list[Card]                     # Ready, top first
    skipped: list[str]                    # what was ignored, and why


def parse_wanted(text: str) -> list[dict]:
    """board.json: {"items": [{"ref": "owner/repo#N", "status": "Ready", "size": "S",
    "note": "why"}, ...]}."""
    data = json.loads(text)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise BoardError('board.json has no "items" list')
    return [i for i in items if isinstance(i, dict) and isinstance(i.get("ref"), str)]


def plan(cards: list[Card], wanted: list[dict], overrides: list[Override],
         statuses: dict[str, str], sizes: dict[str, str]) -> Plan:
    """What to change so the board matches the prioritizer's wishes, within the rules.

    statuses and sizes map lower-case option names to the board's spelling.
    Cards the prioritizer didn't mention stay as they are.
    """
    by_ref = {c.ref.lower(): c for c in cards if c.open}
    ov = {o.id: o for o in overrides}
    changes, skipped = [], []
    final = {c.id: c.status for c in cards}
    order: list[Card] = []
    for w in wanted:
        c = by_ref.get(w["ref"].lower())
        if c is None:
            skipped.append(f"{w['ref']}: no open card for it")
            continue
        if c.status.lower() in LOCKED:
            skipped.append(f"{c.ref}: in {c.status}, which only the maintainer changes")
            continue
        o = ov.get(c.id)
        status = str(w.get("status") or "")
        if status:
            name = statuses.get(status.lower())
            if status.lower() not in SETTABLE or name is None:
                skipped.append(f"{c.ref}: status {status!r} isn't one the factory sets")
            elif o and o.status is not None and name != o.status:
                skipped.append(f"{c.ref}: the maintainer put it in {o.status}")
            else:
                final[c.id] = name
                if name != c.status:
                    changes.append((c, STATUS, name))
        size = str(w.get("size") or "")
        if size:
            name = sizes.get(size.lower())
            if name is None:
                skipped.append(f"{c.ref}: no size {size!r} on the board")
            elif o and o.size is not None and name != o.size:
                skipped.append(f"{c.ref}: the maintainer sized it {o.size}")
            elif name != c.size:
                changes.append((c, SIZE, name))
        if final[c.id].lower() == READY.lower() and c not in order:
            order.append(c)

    # Ready cards the prioritizer didn't mention keep their place, below the rest.
    order += [c for c in cards if c.open and final[c.id].lower() == READY.lower()
              and c not in order]

    # Cards the maintainer placed in Ready go back where they put them:
    # below the same card, or at the top.
    placed = [c for c in cards if c in order and ov.get(c.id) and ov[c.id].after is not None]
    ranked = list(order)
    order = [c for c in order if c not in placed]
    tops = 0
    for c in placed:
        after = ov[c.id].after
        anchor = next((n for n, x in enumerate(order) if x.ref.lower() == after.lower()), None)
        if after == "":
            order.insert(tops, c)
            tops += 1
        elif anchor is not None:
            order.insert(anchor + 1, c)
        else:       # the card it sat below has left Ready: keep the ranked place
            order.insert(min(ranked.index(c), len(order)), c)
    return Plan(changes, order, skipped)


def apply(project, cards: list[Card], p: Plan) -> int:
    """Make the changes; returns how many mutations it took."""
    calls = 0
    for card, field, value in p.fields:
        project.set(card.id, field, value)
        calls += 1
    # Move only the Ready cards out of order: the longest run already in
    # order stays, and each other card goes directly below the card that
    # should be above it (or to the top).
    wanted_ids = [c.id for c in p.order]
    current = [c.id for c in cards if c.id in set(wanted_ids)]
    stay = lcs(current, wanted_ids)
    for n, item in enumerate(wanted_ids):
        if item not in stay:
            project.move(item, wanted_ids[n - 1] if n else None)
            calls += 1
    return calls


# ── after a coding session ───────────────────────────────────────────────────

def result_column(result: str, labels: set[str], has_pr: bool) -> str:
    """The column a card goes to when a coding session on it ends.

    result is the session's FACTORY_RESULT (or "timeout", "no-result",
    "sandbox-failed"); labels are the lower-case labels on the item and on
    its open PRs; has_pr says whether it has an open PR (or is one).
    """
    if result in ("worked", "needs-input", "nothing-to-do"):
        # The coder labels what waits on the maintainer: Blocked for a
        # major decision, Needs Review for review or an implementation question.
        if "blocked" in labels:
            return BLOCKED
        if "needs review" in labels or (result == "worked" and has_pr):
            return NEEDS_REVIEW
        if result == "needs-input":
            return BLOCKED          # a question was asked, but not labelled
        if result == "nothing-to-do":
            return TRIAGE           # for the prioritizer to judge again
    # worked without a PR (more to do), or the session failed (blocked,
    # timeout, ...): back to Ready, where the prioritizer re-ranks it.
    return READY


# ── for the prioritizer's prompt ─────────────────────────────────────────────

def describe(cards: list[Card], statuses: list[str], notes: dict[str, str] | None = None) -> str:
    """The board as markdown: each column's cards, in board order, with the
    prioritizer's notes from last time."""
    notes = notes or {}
    lines = []
    for status in statuses:
        column = [c for c in cards if c.open and c.status == status]
        lines.append(f"**{status}** ({len(column)})" + (" (top = rank 1)" if status == READY else ""))
        for c in column:
            line = f"- {c.ref}" + (f" (size {c.size})" if c.size else "")
            if notes.get(c.ref.lower()):
                line += f": {notes[c.ref.lower()]}"
            lines.append(line)
        lines.append("")
    loose = [c for c in cards if c.open and c.status not in statuses]
    if loose:
        lines.append("**No column**")
        lines += [f"- {c.ref}" for c in loose]
    return "\n".join(lines).strip()
