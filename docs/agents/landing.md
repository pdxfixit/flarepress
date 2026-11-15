# Landing

## Landing

`tools/land.sh` is every app's `just land` (README: "Land commits on main" has the app's recipe and
`land.conf`). In order: it stops when the main checkout is flagged `core.bare=true`, printing the `git config
core.bare false` that restores it; it pulls its own flarepress checkout when that is clean and on main, then starts
again on the new copy; fetches the branch and fast-forwards it here, the main checkout's files too (stops when
diverged, or when the pull would overwrite uncommitted edits; offline it goes on); refuses commits touching a
file the main checkout holds uncommitted edits in (`--wait` waits up to `LAND_WAIT_SECONDS`, default 3600);
cherry-picks them in `.worktrees/land-*` (git's `info/exclude` ignores it), settling conflicts in the files
`resolve=` names (a path or glob, first match wins) with `tools/resolve_todo.py`, `tools/resolve_questions.py`
or `tools/resolve_words.py` (long lines word by word), and stopping on any other conflict, or a clash on the
same words, with the worktree kept for `--continue`; runs `after_pick=` after each pick and amends what it changed into that commit; pulls again and rebases the picked commits when the branch moved meanwhile;
runs `test=`; with `ci=gate` pushes `land/<sha>` and waits for the `ci_workflow` run (`LAND_TIMEOUT`, default
900 s); pushes; only then moves the branch here and syncs the touched files (deletions too). A refused push
leaves the main checkout as it was. `tests/test_land.py` covers each step in throwaway repos.

Landing this repo: `just land` from a worktree (its `land.conf` runs `just test`).
