# Commands

## Commands (`just`, from anywhere)

- `just plan <site>`: dry-run deploy, nothing sent.
- `just push <site>`: deploy for real (assets, Worker, the Custom Domains in `wrangler.toml`).
- `just new <domain>` / `just alias <domain> <target>`: scaffold a plain site under `$FLAREPRESS_SITES`
  (`new`: `index.html`, `_headers` with no-cache, nosniff, a referrer policy and a strict CSP,
  `.assetsignore`; `alias`: a Worker that 301s every path to `<target>`).
- `just link <site folder>…` / `just unlink <domain>`: register an app's `site/` folder under
  `$FLAREPRESS_SITES`, as a link named for the site's first route (a relative path is read from where you run
  just). Safe to run again: a link already right is left, a link to somewhere else is re-pointed, and a real
  folder is never touched or removed. A path that is not a site folder (no `wrangler.toml`, or no route with a
  domain name) is refused, the others are still linked, and the exit is 1.
- `just d1 <site> …` / `just kv <site> …` / `just whoami <site>`: wrangler with the same auth.
- `just secret <site> NAME [flags]`: `wrangler secret put NAME` with the same auth (and `${NAME}` ids filled), so a
  Worker secret is set like the site's D1. The value comes on stdin, typed at wrangler's prompt or piped
  (`printf '%s' "$KEY" | just secret <site> NAME`), never as an argument; a NAME that is not letters, digits and `_` is
  refused before wrangler starts. Flags such as `--env production` reach wrangler.
- `just check|gate|stamp|verify|live|rollback <site>`: the app-site steps (below).
- `just sites [domain…]`: every site under `$FLAREPRESS_SITES` answers as its folder says
  (aliases 301 to their target, move pages 200 at / and 301 elsewhere, sites 200, app sites
  serve `/version.json`). Read-only GETs.
- `just harvest [domain…]`: telemetry (below).
- `just events-vendor --client DIR --worker DIR | --standalone DIR [--check]`: copy the telemetry events files into
  an app, or check its copies ("Telemetry events", below).
- `just release [minor]`: start the release workflow by hand (the tests, then the next `v1.M.P` tag and `v1` moved
  to it; `minor` for something new a caller can use). Patches need no hand: a green `main` releases itself.
- `just land [--wait] [<sha>…]` / `just land-continue <worktree>`: land commits on a repo's main, from that repo
  or a worktree of it ("Landing", below). Apps call `tools/land.sh` from their own `just land`.
- `just test`: the tools' tests against a local server. Nothing reaches Cloudflare. GitHub
  runs it with shellcheck (`.github/workflows/test.yml`): on Linux for a pull request, on Linux and
  macOS (`/bin/bash` 3.2, the system `python3`) for `main` and before a release by hand. A branch with
  no pull request is not tested there; `gh workflow run test.yml --ref <branch>` runs both systems, worth
  it before you merge a change to a shell tool. Run `just test` and shellcheck here first, and push once.
