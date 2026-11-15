# Sites and app sites

## Where sites live

A **site folder** is a folder with a `wrangler.toml`. Two kinds:

| Kind | Where | Deployed by |
|---|---|---|
| **App site**: an app with its own repo | a folder in that repo (`site/`), with `site.conf` and maybe `harvest.conf` | the repo's GitHub workflow, on every push to `main` (`uses: pdxfixit/flarepress@v1`); the owner's Mac as a fallback |
| **Plain site**: an alias, a move page, a static page | `~/.config/flarepress/sites/<domain>/` on the owner's Mac (`$FLAREPRESS_SITES`) | the owner, from the Mac: `just push <domain>` |

Every recipe and tool takes `<site>` as a **path** to a site folder, or a **name** under
`$FLAREPRESS_SITES`. A name there may be a link to an app's `site/` folder, so `just
harvest` and `just sites` see every site: `just link <path to the app's site/>` makes it.

An app's `wrangler.toml` points at its files relatively (`[assets] directory = "../web"`,
`main = "../worker/index.js"`). Paths resolve from the folder's real location, as wrangler
resolves them, even when it is reached through a link.

**IDs a public repo must not hold** are written as `${NAME}` in `wrangler.toml`, for
example `database_id = "${D1_DATABASE_ID}"`. `tools/wrangler.sh` fills each from the
environment into `.wrangler.deploy.toml` beside it (removed on exit) and hands wrangler
that; a name with no value stops the run first. On GitHub the values are repo secrets; on
a Mac the app's recipes export them from its config file.

## App sites

A site folder with a `site.conf`. `tools/site.sh <site> <step>`; the GitHub action runs
check, gate, stamp, deploy and verify in that order.

| Step | Does | Changes the site? |
|---|---|---|
| `check [--from DIR]` | on GitHub: the run is for `refs/heads/main` and HEAD is the pushed commit; elsewhere: the main checkout, on `main`, pushed. Both: committed paths clean, `index.html` (and a PWA's manifest and service worker) present | no |
| `gate` | refuses a first publish (no answer at all) unless `FIRST_PUBLISH=1` | no |
| `stamp` | writes `version.json` into the assets folder: the version (`git describe`, or `v<release>-<short commit>` with `release=`), `-dirty` when a committed path has edits, and `commit`, the short commit | no (gitignored in the app) |
| `verify [--want V] [--web DIR]` | the stamped version is live, `compare` files match byte for byte, 200s, a PWA's worker headers | no |
| `live` | status, cache headers, the live version and whether it is main's | no |
| `rollback [--to C] [--yes]` | dry by default; `rollback=redeploy` deploys a throwaway checkout of an old commit from its own site folder (a commit from before the site folder was in the repo cannot be redeployed); `rollback=revert` only prints the revert steps | only with `--yes` |

`site.conf` is `key=value` (no spaces around `=`), read and never run as shell; an unknown key
or a value it does not take (`pwa` 0 or 1, `rollback` redeploy or revert, waits in whole seconds) is an error:
`url`, `committed` (app paths that ship; default the assets folder), `pwa`, `compare`,
`compare_wait`, `version_wait`, `rollback`, `release` (an app-repo file whose first quoted `X.Y.Z` is the app's
release, so one version string names both: `v1.2.174-dce9c71`; `check` and `stamp` fail when it has none).
`tools/site.sh` names each in its header.
