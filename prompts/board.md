## 6. The kanban board

The maintainer also sees the work on a kanban board: a GitHub project
holding every open issue in these repositories, and every open PR that
closes no open issue (a PR that does shows on its issue's card). Its
columns are its Status: @STATUSES@. The controller has just added any
missing items to Triage. Here is the board as it is now:

@BOARD@

Write the board you want to `@BOARD_FILE@`, as JSON. The controller
applies it after you finish; you don't change the board yourself.

```json
{"items": [
  {"ref": "owner/repo#N", "status": "Ready", "size": "S"},
  {"ref": "owner/repo#M", "status": "Blocked", "size": "M"}
]}
```

- One entry per card you have a view on. Use the card's ref as listed
  above: for a PR that shows on its issue's card, the issue's.
- **status**: one of @SETTABLE@.
  - **Ready**: actionable, ranked. List the Ready cards **in rank order**,
    best first: the numbered queue's entries first, in the queue's order,
    then the other actionable items (those in repositories coding agents
    can't work on included), ranked the same way.
  - **Needs review** and **Blocked**: the same meanings as the labels, and
    they should agree with them.
  - **In progress**: work started that a later session continues. (GitHub
    also moves a card here by itself when a PR is linked to its issue;
    move it on when that isn't right.)
  - **Triage**: you haven't been able to judge it yet.
- **size**: your cost, one of @SIZES@ (your S, M and L are the board's S,
  M and L).
- Never Backlog or Done. Backlog is the maintainer's: don't rank, cost or
  list its cards. Done comes from closing or merging, which the board does
  by itself.
- Cards you leave out keep their column and size.

**The maintainer's moves.** Anything on the board that differs from how
the controller left it last time was done by the maintainer, by hand.
These are the moves the controller has noticed and still holds to:

@OVERRIDES@

Keep them. The controller won't move those cards out of the column the
maintainer chose, puts the cards they placed in Ready back where they put
them (at the top, or below the same card), and keeps the size they set,
whatever your file says. So rank around them: if the maintainer moved a
card to the top of Ready, it is also first in your numbered queue (if
coding agents can work on its repository). An override ends when the item
is closed, when the card is moved again, or when a coding session works on
it. If you think one is wrong now, say so in the queue file rather than
working against it.
