# Auth

## Auth

`tools/wrangler.sh`, in order: `CLOUDFLARE_API_TOKEN` when set (GitHub passes the repo's
secret), else the macOS Keychain item `$CLOUDFLARE_KEYCHAIN` (default
`cloudflare-www-deploy`), else wrangler's own login. Give each app repo its **own** token,
limited to its zone (Workers Routes: Edit, DNS: Edit, Zone: Read) plus Account → Workers
Scripts: Edit, and D1: Read only for a site with a D1 binding. Workers Scripts: Edit is
account-wide in Cloudflare; it cannot be narrowed to one Worker.

A cloud agent's network secret does not work for deploys: an agent proxy that sets
`Authorization` on every request to `api.cloudflare.com` also replaces the upload key
wrangler sends for changed files, and the upload fails with 401.
