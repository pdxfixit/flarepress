# Connections to other projects

Flarepress's code is part of what two other projects promise or run. When a change here is on a list below, tell
that project before the change is released (a push to `main` that passes its tests releases itself:
[action.md](action.md)): what changed, and what it has to do.

## Telemetry (pdxfixit/telemetry)

Its runner runs this repo's jobs, and its ingest Worker runs a vendored copy of `events/events-worker.js`.

| Flarepress gives notice when this changes | Because telemetry |
| --- | --- |
| `events/events-worker.js` | vendors it in `worker/vendor/` (`just vendor-events`) |
| the wire: `events/events-client.js`, the record's columns, headers, object names | defines it in `docs/standard.md` §3 and §6, and reads feedback by its object name (`SUGGEST_KEY`) |
| `tools/events_job.py`: arguments, environment, tables, id columns, manifest, exit codes | lists the jobs and their id columns in `telemetry.toml` |
| the converter's contract ([events.md](events.md), "A converter") | runs an app's converter with it: the app whose `run` names `--converter` hears too |
| `tools/harvest.py`: arguments, `harvest.conf` keys, tables, exit codes | runs it for app sites and zone traffic |
| `tools/ci_report.py`, `ci/action.yml`: the `ci.run` record | lists it in `events.toml` and shows it on the stats page |

Telemetry gives notice when `docs/standard.md`, `events.toml`'s format, the job contract (its README) or a job's
arguments in `telemetry.toml` change.

## Privacy (pdxfixit/privacy)

Flarepress has no policy page. Its code keeps promises made in the shared text, `src/_shared/rules.md` and
`src/_shared/feedback.md`, for the apps that use it.

| Promise | Kept here by |
| --- | --- |
| No IP address stored | `events/events-worker.js` never reads it |
| Off means nothing more is sent, except feedback | `events/events-client.js`: `enabled()` and `clear()` |
| Files as sent are kept 30 days | `tools/events_job.py`: stored objects go at `ack`, rejected ones after `KEEP_REJECTED_DAYS` |
| The random code goes one year after its event | `tools/events_job.py`: a device date later than the upload's arrival never dates a player (`day_players`), and `events.received` gives the arrival day to telemetry's one-year rule |
| Feedback carries only its text, the app's version and the date | `handleFeedback` in `events/events-worker.js` |
| Country is the finest place kept | `tools/harvest.py` copies Cloudflare's daily totals by country; a D1 table it copies holds what the app put there |

Flarepress gives notice when a change alters what is collected, stored or sent, who receives it, how long it is kept,
or a default or switch. If it would make the shared text false, the owner approves new wording there before release.
Privacy gives notice when either shared file changes; check the code against it then.
