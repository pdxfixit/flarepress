# flarepress

Deploys static sites and small Workers to Cloudflare Workers (Static Assets). This repo
is the **code only**: the deploy steps, a GitHub action, and the telemetry harvest.
Each site's config lives with the site. **This repo is public:** no domain, person,
account or database ID belongs in it (`tests/test_public.py` fails on them).

## Ownership and authority

**Claude, as an agent, is this repo's code owner.** The humans don't write this code, so Claude is expected and authorized to make all code changes.

**Claude agents manage this repo, with the owner's standing approval (2026-11-14) to decide repo upkeep without asking first.** Read [docs/agents/ownership.md](docs/agents/ownership.md) before you merge, land or delete anything. More agent instructions live in [docs/agents/](docs/agents/README.md).

## Where the detail lives

Detail is in [docs/agents/](docs/agents/README.md). Read the file when:

| File | Read it when |
| --- | --- |
| [ownership.md](docs/agents/ownership.md) | before you merge, land, or delete branches, worktrees or remote branches |
| [landing.md](docs/agents/landing.md) | you land commits with `just land` or `tools/land.sh`, or land.sh stops |
| [commands.md](docs/agents/commands.md) | you need a `just` recipe: plan, push, new, alias, link, d1, kv, secret, sites, release, test |
| [sites.md](docs/agents/sites.md) | you work with a site folder, `site.conf`, `${NAME}` ids or the app-site steps |
| [auth.md](docs/agents/auth.md) | a deploy needs a Cloudflare token or fails with 401 |
| [action.md](docs/agents/action.md) | you wire an app repo to `pdxfixit/flarepress@v1`, or cut or move a release tag |
| [harvest.md](docs/agents/harvest.md) | you touch `tools/harvest.py` or a `harvest.conf` |
| [events.md](docs/agents/events.md) | you touch `events/`, `tools/events_job.py`, or vendor the events files into an app |
| [ci-report.md](docs/agents/ci-report.md) | you touch `ci/action.yml` or `tools/ci_report.py` |
| [connections.md](docs/agents/connections.md) | you change `events/`, `tools/events_job.py`, `tools/harvest.py` or the CI report: who to tell |

## App sites, Telemetry harvest, Telemetry events

Other repos name these sections. They moved: App sites to [sites.md](docs/agents/sites.md), Telemetry harvest to [harvest.md](docs/agents/harvest.md), Telemetry events to [events.md](docs/agents/events.md).

## Rules for this repo

- Public: no real domain, person, account ID, zone ID or database ID in any file. Tests use
  `example.com`, `*.test` and `*.invalid`. `tests/test_public.py` checks every tracked file.
- Tools are bash (3.2 safe: macOS `/bin/bash`) or stdlib Python 3.8+. No packages. The events files are plain ES
  modules with no packages, tested with Node's own runner (`node --test`).
- Every change ships with a test that fails without it.
- Work in a worktree on its own branch, and land with `just land` from it ([landing.md](docs/agents/landing.md)). Never
  push `main` by hand, and never switch the main checkout's branch.
- Before you delete unlanded work or remote branches, save a `git bundle` of the refs ([ownership.md](docs/agents/ownership.md)).
