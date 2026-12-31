# Agent instructions

Detail that does not fit in [AGENTS.md](../../AGENTS.md), which stays the short contract and links here.

| File | Read it when |
| --- | --- |
| [ownership.md](ownership.md) | before you merge, land, or delete branches, worktrees or remote branches |
| [landing.md](landing.md) | you land commits with `just land` or `tools/land.sh`, or land.sh stops |
| [commands.md](commands.md) | you need a `just` recipe: plan, push, new, alias, link, d1, kv, secret, sites, release, test |
| [sites.md](sites.md) | you work with a site folder, `site.conf`, `${NAME}` ids or the app-site steps |
| [auth.md](auth.md) | a deploy needs a Cloudflare token or fails with 401 |
| [action.md](action.md) | you wire an app repo to `pdxfixit/flarepress@v1`, or cut or move a release tag |
| [harvest.md](harvest.md) | you touch `tools/harvest.py` or a `harvest.conf` |
| [events.md](events.md) | you touch `events/`, `tools/events_job.py`, or vendor the events files into an app |
| [ci-report.md](ci-report.md) | you touch `ci/action.yml` or `tools/ci_report.py` |
| [connections.md](connections.md) | you change `events/`, `tools/events_job.py`, `tools/harvest.py` or the CI report: who to tell |
