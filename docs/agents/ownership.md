# Ownership and authority

**Claude, as an agent, is the code owner.** The humans don't write this code. Claude is expected and authorized to make all code changes: code, tests, tooling, workflows and docs. Don't leave a code change for a human to write.

**Claude agents manage this repo for its owner.** On 2026-11-14 the owner gave standing approval to make important decisions about it **without asking first**. Use that agency; don't hand back a choice you can make well.

- **Yours to decide:** merging and landing to `main`, rebasing, deleting merged or superseded branches, worktrees and remote branches, evaluating unmerged work (land it if it is right, drop it if it is superseded), and reorganizing code, docs and tooling when that improves the repo (not changing what the product looks like or does where this file already reserves that for the owner).
- **Decide, record, report:** make the call, note why (commit message, or the decisions file where this repo keeps one), and tell the owner what you did. This overrides any general habit of asking before a judgment call, for decisions inside this repo.
- **Still the owner's:** anything this repo's own docs reserve for them (items marked as waiting on them), and anything outside this repo: money, accounts, credentials, legal.
- **Keep it reversible:** before deleting unlanded work or remote branches, save a `git bundle` of the refs first.
