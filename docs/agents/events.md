# Telemetry events

## Telemetry events

One shared wire format for apps' usage events, so every app sends and stores them the same way (the telemetry
repo's `docs/standard.md` §3 and §6). Three parts, one per place, all in this repo so they cannot drift:

| Part | File | Runs in |
|---|---|---|
| Client | `events/events-client.js` | the app's page: `track(event, details)`, queued and batched |
| Worker | `events/events-worker.js` | the app's own Worker: `handleEvents(request, env, opts)` for `POST /api/events` |
| Standalone Worker | `events/events-standalone.js` | a Worker of its own, for an app with no site (a watch app) |
| Job | `tools/events_job.py` | the telemetry runner: R2 to `events.sqlite3` and the daily tables |

**The wire.** `POST /api/events` on the app's own origin, `Content-Type: text/plain`, one JSON record per line
(the standard's twelve columns, `details` as an object), at most 64 KB. The batch id, a random UUID, is the
`X-Batch` header, or `?batch=<uuid>` in the URL: `navigator.sendBeacon` cannot set headers. A retry reuses it.
The Worker checks method, origin (or key), type, size and id, then writes the body unread to
`v1/<UTC day>/<batch>.jsonl` in R2 and answers 204. It never parses the body, never reads the IP address and logs
nothing. 403 origin or key, 405 method, 413 size, 415 type, 400 id or empty body, 503 R2.

**Vendoring.** An app copies the files in; it never imports them from here. From a flarepress checkout, with
paths from where you run it:

```sh
just events-vendor --client ../app/web --worker ../app/worker          # a web app
just events-vendor --standalone ../app/telemetry                       # an app with no site
just events-vendor --client ../app/web --worker ../app/worker --check  # exit 1 if a copy is missing, edited or behind
```

Each copy starts with three comment lines naming its source and the sha256 of the original, so an edit inside the
app shows up (its body no longer matches its header). Change a file here, release, and vendor it again.

**Wire it in an app's Worker** (the `/api/events` route goes before the assets):

```js
import { handleEvents } from "./events-worker.js";
if (url.pathname === "/api/events") {
  return handleEvents(request, env, { bucket: "EVENTS", origins: ["https://app.example.com"] });
}
```

`opts`: `bucket` (the R2 binding's name), `origins` (exact `Origin` values), `key` (`{ header, secret }`: the
header must equal the Worker secret of that name, for a native app, which sends no `Origin`). A site whose
`Referrer-Policy` is `no-referrer` sends `Origin: null` and is refused: keep `strict-origin-when-cross-origin`.

**The feedback box: `handleFeedback`** (same file, vendored with it) takes what a person types into an app's
Feedback dialog: `POST /api/feedback`, `text/plain`, 1 to 4096 bytes, `X-Feedback` (a UUID per message) and
`X-App-Version`. It writes `v1/<app>/<UTC day>/<version>-<id>.txt` to the one bucket every app's feedback shares
(`app-suggestions`); the telemetry runner's pull copies each to the owner's notes and deletes it. `opts`: `bucket`,
`app` (the prefix), `origins` (the site only: no key opens it), `limiter` (a rate-limit binding, keyed by the app's
name, never the sender's address). 204 stored; 400, 403, 405, 413, 415, 429, 503 as for events.

```js
if (url.pathname === "/api/feedback") {
  return handleFeedback(request, env, { bucket: "FEEDBACK", app: "example", origins: [ORIGIN], limiter: "FEEDBACK_LIMITER" });
}
```

**The R2 binding** in the app's `site/wrangler.toml` (the bucket is made once, by the owner):

```toml
[[r2_buckets]]
binding = "EVENTS"
bucket_name = "example-app-events"
```

**The client**, loaded as a module by the page (CSP `connect-src 'self'` covers it):

```js
import { init, track, clear } from "./events-client.js";
init({ app: "example", version: VERSION, player: () => playerId, screen: () => screenName,
       enabled: () => settings.telemetry });
track("control.use", { control: "pencil", group: "tools", layout: "rail", vw: innerWidth, vh: innerHeight, input: "touch" });
// the switch's handler, when it is turned off: clear();
```

`init` options: `app`, `version`, `player` (the app's plain random id, a string or a function; the client never
makes or hashes one), `screen` (a function), `enabled` (a function, read on every call), and optionally
`endpoint` (default `/api/events`), `interval` (300000 ms, 5 minutes), `maxRecords` (5000), `form` (default from the shortest
screen side and a coarse pointer: `phone` under 600 px, `tablet`, or `desktop`). It fills `platform` `web`,
`session` (random per page load), `seq`, `at` (UTC ms) and `tz` (minutes east of UTC). Records queue in memory and
`localStorage`; batches go every 5 minutes while shown, and by beacon when the page is hidden or on `pagehide`. A batch
is dropped only after a 2xx. A page that closed with records queued is sent by the app's next page load. While
`enabled()` is false nothing is recorded or sent, and queued records are cleared; it is checked again before each
batch, so only a request already on its way finishes. Register the app's own
`visibilitychange` listener before `init`, so its `app.background` record rides the beacon.

**A native app** posts the same batches to the standalone Worker with an `X-Events-Key` header equal to its
secret `EVENTS_KEY` (`just secret <site> EVENTS_KEY`); `EVENTS_ORIGINS` (a var, comma-separated) may also allow
browser origins. Its site folder's `wrangler.toml` has `main = "../telemetry/events-standalone.js"` and the
`EVENTS` binding.

**The runner job** (`telemetry.toml` in the telemetry repo), one per app and bucket:

```toml
[jobs.example-events]
repo = "flarepress"
run = ["python3", "tools/events_job.py", "pull", "--app", "example", "--bucket", "example-app-events",
       "--events", "{src}/telemetry/events.toml"]
ack = ["python3", "tools/events_job.py", "ack", "--bucket", "example-app-events"]
secrets = { R2_ACCESS_KEY_ID = "...", R2_SECRET_ACCESS_KEY = "...", R2_ACCOUNT_ID = "..." }
d1 = ["daily_events", "daily_players"]
[jobs.example-events.ids]
events = { columns = ["player"], time = "at", unit = "ms" }
day_players = { columns = ["player"], time = "day", unit = "iso", drop = true }
```

`pull` lists `v1/` (at most 100,000 names), reads at most 1000 new objects a run, and checks each line: exactly the twelve columns, the right
types, `app` equal to `--app`, `platform` equal to the app's in `events.toml`. It writes this run's new events to
`$TELEMETRY_OUT/events.sqlite3` (table `events`, key `app, session, seq`, plus `received`, the UTC day the upload
arrived), adds counts to `daily_events` (keyed by
day, app, platform, form, version, event, and `key`: a sorted JSON object of the event's `summary` keys from
`events.toml`, null when absent), adds to `day_players` and recounts `daily_players` (never lower: `day_players` is emptied after a year), all in `data.sqlite3`,
keeps each object under `raw/` and writes `manifest.json`. `event_batches` in `data.sqlite3` has one row per
object, so a batch id is counted once, however many times or days it arrived. Its `sha256` was made
with player codes in it, so the telemetry runner may set it to null after a year; the batch id still counts once. An event or details key that
`events.toml` lacks is stored, counted and named in the output. A `screen.view` with no `to` gets the
record's `screen` as its `to`: the app has already moved when it sends one. `ack` deletes exactly the manifest's `delete`
keys. Exit 0, 75 when R2 does not answer, 1 on any other failure. `--events` defaults to
`../telemetry/events.toml` beside this repo. The R2 token: Object Read & Write, that bucket only.

**A rejected object goes after 30 days** (the owner, 2026-12-29). An object with a bad line, a batch id that came
with other bytes, or a name the Worker never writes is rejected. An upload's good lines are stored all the same. Its
bytes are copied once under `raw/rejected/` (a strange name under `raw/rejected/unnamed/`), which the runner deletes
after the job's `keep_raw_days`. The object stays in the bucket for 30 days from the day it arrived: the day in its
name, else the bucket's last-modified date. Every run names it (`⚠️  left …`). The run that finds it 30 days old reads
it once more, copies it again only when its hash is not the recorded one, names it (`🗑️  rejected and past 30 days
…`) and lists it for `ack`. `ack` takes a name the Worker never writes only when it is listed that way.
Waiting objects never take a new one's place in the 1000: new objects are read first, then up to 1000 known ones, the
ones past 30 days before the rest. A known one is a rejected object's last look, or a download that was not the
listed size (`status` `short` in `event_batches`), which is tried again until it reads whole or is 30 days old. A line
with a number JSON cannot hold (`NaN`, or one too big for a float such as `1e999`) is a bad line; an integer of any size
stays as text in `details`.

**A device's clock can be ahead** (the owner, 2026-12-29: the year counts from the day the data arrived if the
device's date is later). `events.at` and `daily_events.day` keep the device's date. `day_players`, and so
`daily_players`, file the player under the arrival day when the device's date is later, and `events.received` gives
that day to the runner's one-year rule for ids. Name both tables in the job's `ids`:
`events = { columns = ["player"], time = "at", unit = "ms" }` besides `day_players`.

**A converter** is for an app whose uploads cannot be the wire format (a compressed log of its own). It is one Python
file in the app's repo, stdlib only, Python 3.8+; `events_job.py` does the rest: R2, the manifest, the tables, the
counts, duplicates and deletion. Name it on both commands, or `ack` refuses the app's object names and deletes nothing:

```toml
run = ["python3", "tools/events_job.py", "pull", "--app", "example", "--bucket", "example-app-events",
       "--events", "{src}/telemetry/events.toml", "--converter", "{src}/example/telemetry/converter.py"]
ack = ["python3", "tools/events_job.py", "ack", "--bucket", "example-app-events",
       "--converter", "{src}/example/telemetry/converter.py"]
```

| It defines | What it is |
|---|---|
| `KEY` | the object names, a compiled pattern matched from the start of the name (`v1/…`), ending in `$`. Group `day`: the UTC upload day. Group `batch`: the upload's id, the same when the same bytes are sent again |
| `check(name, data)` | why the upload is refused, as short text without any player id, or `None`. `data` is the object's bytes, whole (their size matches the listing) and named as `KEY` says |
| `convert(uploads, db)` | yields `(upload.key, record)` for every event. Called once a run with all its new uploads, and not at all when there are none |
| `carry(db)` | optional: yields `(key, batch, day, bytes, sha256, reason)` for each upload the app's earlier job read; `reason` is `None` for a stored one, else why it was rejected |

- An upload has `key`, `batch`, `day`, `modified` (R2's last-modified time, as text) and `data`. They come in no useful
  order: a session that spans uploads is the converter's to sort.
- A record is a dict of the twelve columns with `details` a dict. It passes the same check as a line of the wire format,
  except that `tz` may be `None` and `at` may be 0. One that fails is not stored: its upload is rejected, as for a bad
  line, and its other events are stored. An exception fails the run, and nothing is stored or deleted.
- `db` is `data.sqlite3`. The converter makes and keeps its own tables there (`CREATE TABLE IF NOT EXISTS`, a primary
  key, no name this job uses) and never writes this job's. Do not commit: the job does, after the last record.
- A details key that starts with `_` is the converter's own and is not named as unlisted.
- An upload `check` refuses is read and checked again every run until its 30 days are up, so a corrected converter
  still takes it, and it holds no batch id: the same upload sent again whole is stored.
- `carry` is called every run before the listing. Its rows go into `event_batches` unless they are there, so an upload
  the earlier job stored is deleted and never converted again. Keep it until that job's tables are gone.
- A summary value longer than 200 characters is cut there in `daily_events.key`; the event keeps it whole.
- With a converter, `event_batches` counts events, not lines, in `lines`, `good` and `bad`.
- When a batch id or an object's hash is made from text that holds a short player id, it can give the id back. The job's
  `ids` may drop `event_batches` rows after a year (the earlier job's table with them, or `carry` puts them back) only
  when the app itself discards unsent data well before that: an upload sent again after its row went is counted twice.
