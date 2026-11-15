# Using the action and releases

## Using the action

```yaml
on: { push: { branches: [main] } }
permissions: { contents: read }
concurrency: { group: deploy, cancel-in-progress: false }
jobs:
  deploy:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7.0.1
        with: { fetch-depth: 0 }
      - uses: pdxfixit/flarepress@v1
        with: { site: site }
        env:
          CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}
          CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}
```

Run the app's own tests before the action and its live checks after it. **Releases are
rolling tags** (the owner, 2026-10-15): app repos use `@v1` (and check out `ref: v1`), so
moving `v1` releases to every site's next deploy, with no commit in the app repos. Moving
the tag is the release step. **Patch releases are automatic** (the owner, 2026-10-29: "Auto after green
tests"): when `test` passes on Linux and macOS for a push to `main`, `.github/workflows/release.yml`
tags that exact commit as the next `v1.M.P` and moves `v1` to it, if a file callers use changed
(`action.yml`, `ci/`, `tools/`, `events/`; `RELEASE_WHEN=changed`). `test.yml` runs the ci report from
its own checkout (`./ci`), so a broken action fails there before `v1` moves, and this repo's own jobs
never depend on `v1`. A late test run for an older commit never moves `v1` back. **A minor release is by
hand**: Actions → release → Run workflow, `just release minor`, or the GitHub API (an agent may start
it); it runs the tests first. Either way, `tools/release.sh --push` runs in a job that can write and runs
no tests, puts the commits since the last release in the tag's message, and moves `v1` annotated and on
the commit, with the repo's own token. A commit already released says so and tags nothing. A change that breaks a caller is a new major tag, `v2`, which each app moves to on purpose.
