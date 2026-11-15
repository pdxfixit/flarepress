# Telemetry harvest

## Telemetry harvest

`just harvest [domain...]` (`tools/harvest.py`) copies each site's D1 tables and
Cloudflare's daily analytics into one SQLite archive on the owner's machine, kept forever. With no
domain it does every folder with a `harvest.conf`. A second run adds nothing new; the
last `--days` (default 30) of analytics are re-copied, so partial days fill in. It
prints one line per step and exits 1 when any step failed; what worked is kept. When
every failure was Cloudflare not answering (no connection, a timeout, a 5xx or a 429), it
exits 75 instead, which the telemetry runner (pdxfixit/telemetry) logs without alarming.

**From the telemetry runner:** the runner calls `python3 tools/harvest.py <domain> --db
<file>` with `HARVEST_TOKEN` set, in a fresh cloud container. The file is seeded with the
archive from the runner's last stored run, so harvest's append and upsert rules work as they
do on a Mac. Every table harvest makes has a primary key, is a rowid table and has plain
identifier names, as the runner requires.

`harvest.conf` is `key=value`, read and never run as shell; an unknown key is an error.

| Key | Means | Default |
|---|---|---|
| `db` | the archive (`~` expands) | `~/.local/state/<domain>/telemetry.sqlite3` |
| `keychain` | Keychain service holding the read-only token (`HARVEST_TOKEN` overrides) | `cloudflare-analytics-read` |
| `account` | account id | from the zone lookup |
| `zone` | zone name | the first route's host in `wrangler.toml`, or its nearest parent the token can see (`app.example.com`, then `example.com`) |
| `analytics` | `1` copies Cloudflare's daily stats into `cf_http_daily`, `cf_http_country`, `cf_http_status`, `cf_http_browser` and, for a site with a Worker, `cf_workers_daily` | `1` |
| `table` | one D1 table a line: `<name> append <idcol>` (new rows by id), or `<name> upsert <pk,..> [min=c,..] [max=c,..] [cols=a,b,..] [as=local]` (every row; `cols=` keeps secrets out) | none |

Local tables are made from D1's own columns and gain any column D1 adds; none is ever
dropped. A table D1 lacks yet is skipped with a note. `harvest_meta` holds the last run
and each step's result.

**The token** (Cloudflare → API Tokens, the one account only):
Account → D1: Read, Zone → Analytics: Read, Account → Account Analytics: Read. Store it with
`security add-generic-password -s cloudflare-analytics-read -a cloudflare -w <TOKEN>`
(a site's `harvest.conf` can name its own service).

**When it runs:** when the owner runs it, or an app repo's recipe calls it,
and daily from the owner's routine. **Read-only against Cloudflare:** it sends D1
only `SELECT` and `PRAGMA table_info` (it refuses anything else) and GraphQL queries;
it never writes to D1 or changes anything in Cloudflare.
