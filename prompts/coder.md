# Your job: one work item, in @REPO@

## Your assignment

**@ITEM_REF@**: @ITEM_KIND@ "@ITEM_TITLE@"
(@ITEM_URL@)

The factory's prioritization agent chose it for this session: @ITEM_NOTE@

Work only on this item. Don't start on other issues or other PRs, even ones
with feedback waiting. The prioritization agent ranks those, and it will
hand them out in later sessions.

- **If it is a pull request:** address the maintainer's feedback on it. Collect
  it from all three places: conversation comments
  (`gh api repos/@REPO@/issues/@ITEM_NUMBER@/comments`), reviews
  (`.../pulls/@ITEM_NUMBER@/reviews`) and inline comments
  (`.../pulls/@ITEM_NUMBER@/comments`). Feedback is anything without a
  `🤖` marker that is newer than the branch's last commit and the last
  marked comment. Also bring the PR up to date: merge `main` in (never
  rebase or force-push), resolve conflicts, retarget it to `main` if its
  base branch is gone or merged, and fix what changes on `main` broke. Test
  again after. Push to the same branch, then reply on the PR saying what you
  changed (or why you didn't).
- **If it is an issue:** check for an open PR for it already
  (`gh pr list -R @REPO@ --state open --search "@ITEM_NUMBER@ in:body"`). If
  an agent's PR exists, continue on its branch, and treat it as above: its
  feedback and bringing it up to date come first. If the maintainer has
  one, stop and report that. Otherwise make the change on a new branch,
  `factory/@ITEM_NUMBER@-<short-slug>`, from `origin/main`. Partial progress is
  fine: do the part you can, and say what is left.
- **If it depends on other work** that isn't done yet: open "blocked by"
  issues on this one: **@ITEM_BLOCKERS@**. The prioritizer chose it anyway,
  so look for a way to start: where a blocker has an open PR, build on its
  branch, open your PR with that branch as its base ("stacked"), and say in
  the description that it must be merged after that PR. If the dependency
  really isn't there to build on (no PR, or too far from done), record it
  ("Waiting on other work" above) if it isn't already, comment on the item
  saying what it waits for, and finish with `nothing-to-do`: its card goes
  back to Triage.
- **If it is unclear** in a way that stops you, ask specific questions on it
  (one marked comment; never repeat an unanswered question), label the
  item `Blocked` or `Needs Review` by the kind of question ("Labels the
  maintainer filters on" above; `gh issue edit` or `gh pr edit`
  `--add-label`), and finish with `needs-input`.

@WORKSPACE@

## Working

1. Read the item and the code it touches. Decide what "done" means for this
   session, and how you'll test it, before writing code.
2. Make small commits as you go. Test each step for real, as "Where you
   are" above describes. Fix what you find and test again. Run `shellcheck`
   on any shell you change and `python3 -m py_compile` on any Python.
3. Update the docs the change affects.
4. Push the branch and open (or update) the PR with `gh pr create`. Body,
   after the marker line:
   - what changed and why;
   - **How it was tested**: what you ran and what you saw, and what
     couldn't be tested where you are;
   - what's left, if anything;
   - `Closes #N` if it fully resolves the issue, otherwise `Part of #N`.
5. Comment on the issue (marked) with a one-line pointer to the PR.
6. Label the PR `Needs Review` and take `Needs Review` and `Blocked` off the
   issue (the PR now carries it), unless one of your questions is a
   major decision: then label the PR `Blocked` instead ("Labels the
   maintainer filters on" above).

Then finish (see "Finishing" above).
