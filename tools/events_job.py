#!/usr/bin/env python3
"""The telemetry runner's job for an app's event batches in R2 (the shared wire format, docs/agents/events.md).

    events_job.py pull --app APP --bucket BUCKET [--events FILE] [--converter FILE]
    events_job.py ack --bucket BUCKET [--converter FILE]

The runner (pdxfixit/telemetry, README "The job contract") runs it from this repo's root in a fresh container:

  pull  lists v1/ in the bucket, downloads each object not read before (at most MAX_OBJECTS a run; the rest wait for
        the next run), checks every line against the standard's record (§3 of the telemetry repo's docs/standard.md),
        and writes:
          $TELEMETRY_OUT/events.sqlite3   table `events`: this run's new events, key (app, session, seq), each with
                                          `received`, the UTC day its upload arrived
          $TELEMETRY_OUT/data.sqlite3     the job's archive, added to: `daily_events` (counts by day, app, platform,
                                          form, version, event and the event's summary keys), `day_players` (who
                                          played each day), `daily_players` (how many), and `event_batches` (one row
                                          per object, so none is counted twice)
          $TELEMETRY_OUT/raw/<key>        each object as it came; one with a bad line under raw/rejected/<key>
          $TELEMETRY_OUT/manifest.json    "delete": the objects stored, "left": the objects kept in the bucket
  ack   deletes exactly the objects manifest.json lists under "delete", and nothing else. The runner calls it only
        after it stored the run.

--events is the event list, events.toml in the telemetry repo: each event's `summary` keys say what daily_events
counts it by, and its `details` keys which keys are expected. Default: ../telemetry/events.toml beside this repo
(the runner's {src}/telemetry/events.toml). An event or details key the list does not have is stored and counted,
and named in the output: the list is fixed, not the data.

The check. A line is a JSON object with exactly the record's columns, of the right types, for --app. A line that
fails is not stored; the object's good lines are. The object is rejected: its bytes go once under raw/rejected/ (the
runner deletes those after the job's keep_raw_days), and it stays in the bucket, named in every run's output, until
KEEP_REJECTED_DAYS after it arrived. Then it is read once more, named again, and listed under "delete". A batch id
that came with other bytes, and an object not named as the Worker names it, are rejected whole and go the same way.
The arrival day is the one in the object's name, else the bucket's last-modified date.
An object already read never takes a new one's place: a run lists every name (up to MAX_PAGES pages), reads up to
MAX_OBJECTS new ones, and only then up to MAX_OBJECTS it knows (a rejected one's last look, a short download again).

Devices with a wrong clock. An event keeps the time its device gave it. Its player is filed in `day_players` under the
arrival day when the device's date is later, so the runner's one-year rule for ids (and `daily_players`) never waits
for a date that is years away; `events.received` tells the rule the same for the events.

Duplicates. The client sends a batch again with the same id until it gets a 2xx, and a retry across midnight UTC lands
under the next day's name. A batch id already stored is not counted again; the copy is deleted when its bytes match,
or when the first one's hash was blanked: it was made with player codes in it, so the runner may drop it after a year.
Within a run, an event key seen twice is stored and counted once.

Environment: TELEMETRY_OUT; R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY (an R2 token, Object Read & Write on this
bucket only); R2_ACCOUNT_ID, the Cloudflare account (kept out of this public repo). R2_ENDPOINT replaces the
Cloudflare endpoint (the tests' stand-in R2).

An app whose uploads are not the wire format brings a converter (--converter, a Python file in the app's repo, on both
commands): it names the uploads, checks each one and turns them into the standard's records; everything else is this
job's. docs/agents/events.md, "A converter", is its contract. Without one, nothing here differs.

Exit codes: 0 pulled (an empty bucket too), 75 R2 unreachable, 1 failed, 2 usage. Stdlib only, Python 3.8+: on 3.11+
events.toml is read with tomllib, before that with read_toml below, which takes the subset events.toml uses.
"""
import argparse
import collections
import datetime
import hashlib
import hmac
import importlib.util
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

PREFIX = 'v1/'
UNREACHABLE = 75
KEEP_REJECTED_DAYS = 30   # a rejected object leaves the bucket this many days after it arrived
MAX_OBJECTS = 1000   # new objects read per run, and known ones read again: one run's work stays bounded
# Pages of 1000 names listed per run. A daily run reads at most 1000 new objects, so at most about 30 pages of rejected
# ones can wait out their KEEP_REJECTED_DAYS: the listing gets past them to the new ones.
MAX_PAGES = 100
S3 = '{http://s3.amazonaws.com/doc/2006-03-01/}'
UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
# the Worker's object name: v1/<UTC day>/<batch>.jsonl (events/events-worker.js objectKey)
KEY = re.compile(r'^v1/(?P<day>\d{4}-\d{2}-\d{2})/(?P<batch>' + UUID + r')\.jsonl$')
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_EVENTS = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'telemetry', 'events.toml')

COLUMNS = ('app', 'platform', 'form', 'version', 'player', 'session', 'seq', 'at', 'tz', 'event', 'screen', 'details')
PLATFORMS = ('web', 'android', 'ci')   # ci: a GitHub Actions job (tools/ci_report.py)
FORMS = ('phone', 'tablet', 'watch', 'desktop', 'runner')
MAX_AT = 253402300800000   # 10000-01-01 UTC in ms: past it a time is not a date
MAX_SEQ = 2 ** 63          # SQLite's integers end here
MAX_TEXT = 200             # longest version, session, event or screen name taken

EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS events (
    app      TEXT NOT NULL,
    platform TEXT NOT NULL,
    form     TEXT NOT NULL,
    version  TEXT NOT NULL,
    player   TEXT,
    session  TEXT NOT NULL,
    seq      INTEGER NOT NULL,
    at       INTEGER NOT NULL,   -- UTC, epoch ms
    tz       INTEGER NOT NULL,   -- UTC offset, minutes
    event    TEXT NOT NULL,
    screen   TEXT,
    details  TEXT NOT NULL,      -- a JSON object
    received TEXT NOT NULL,      -- the UTC day the upload arrived; the event's own time can be a wrong clock's
    PRIMARY KEY (app, session, seq)
);
"""

DATA_DDL = """
CREATE TABLE IF NOT EXISTS daily_events (
    day      TEXT NOT NULL,      -- UTC YYYY-MM-DD of the event's `at`
    app      TEXT NOT NULL,
    platform TEXT NOT NULL,
    form     TEXT NOT NULL,
    version  TEXT NOT NULL,
    event    TEXT NOT NULL,
    key      TEXT NOT NULL,      -- JSON object of the event's summary keys (null when absent), sorted
    n        INTEGER NOT NULL,
    PRIMARY KEY (day, app, platform, form, version, event, key)
);
CREATE TABLE IF NOT EXISTS day_players (
    day      TEXT NOT NULL,      -- the event's day, or the day it arrived when the device's date is later
    app      TEXT NOT NULL,
    platform TEXT NOT NULL,
    form     TEXT NOT NULL,
    player   TEXT NOT NULL,
    PRIMARY KEY (day, app, platform, form, player)
);
CREATE TABLE IF NOT EXISTS daily_players (
    day      TEXT NOT NULL,
    app      TEXT NOT NULL,
    platform TEXT NOT NULL,
    form     TEXT NOT NULL,
    players  INTEGER NOT NULL,   -- rows of day_players
    PRIMARY KEY (day, app, platform, form)
);
CREATE TABLE IF NOT EXISTS event_batches (
    key      TEXT PRIMARY KEY,   -- the R2 object's name
    batch    TEXT NOT NULL,      -- its batch id (X-Batch); '' when it is not named as the Worker names objects
    day      TEXT NOT NULL,      -- the day it arrived: the one in its name, else the bucket's last-modified date
    bytes    INTEGER NOT NULL,
    sha256   TEXT,               -- of its bytes, player codes included, so the runner may blank it
    lines    INTEGER NOT NULL,   -- with a converter, the events it made from the upload
    good     INTEGER NOT NULL,   -- lines that passed the check
    added    INTEGER NOT NULL,   -- events stored and counted from it
    bad      INTEGER NOT NULL,
    status   TEXT NOT NULL,      -- stored, duplicate, rejected, or short (not the listed size: it is read again)
    reason   TEXT,
    pulled   TEXT NOT NULL       -- when this job read it, UTC
);
"""


class Unreachable(Exception):
    """R2 did not answer, or answered that it cannot right now: exit 75, and the next run tries again."""


class Fail(Exception):
    """Anything else: the run fails and nothing is stored or deleted."""


def now():
    return datetime.datetime.now(datetime.timezone.utc)


# --- events.toml ---------------------------------------------------------------------------------------------------


def read_toml(text):
    """The TOML events.toml uses: [tables] with dotted and quoted names, key = value, values that are strings,
    integers, true/false, arrays (across lines, with comments and a trailing comma) and one-line inline tables.
    Anything else is a ValueError."""
    p = {'i': 0}
    n = len(text)

    def err(msg):
        line = text.count('\n', 0, p['i']) + 1
        raise ValueError('events.toml line %d: %s' % (line, msg))

    def peek():
        return text[p['i']] if p['i'] < n else ''

    def skip(newlines):
        while p['i'] < n:
            c = text[p['i']]
            if c in ' \t\r' or (newlines and c == '\n'):
                p['i'] += 1
            elif c == '#':
                while p['i'] < n and text[p['i']] != '\n':
                    p['i'] += 1
            else:
                break

    def string():
        p['i'] += 1
        out = []
        escapes = {'"': '"', '\\': '\\', 'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f'}
        while True:
            if p['i'] >= n or text[p['i']] == '\n':
                err('a string is not closed')
            c = text[p['i']]
            p['i'] += 1
            if c == '"':
                return ''.join(out)
            if c == '\\':
                e = text[p['i']:p['i'] + 1]
                p['i'] += 1
                if e in escapes:
                    out.append(escapes[e])
                elif e == 'u' and re.match(r'[0-9A-Fa-f]{4}$', text[p['i']:p['i'] + 4]):
                    out.append(chr(int(text[p['i']:p['i'] + 4], 16)))
                    p['i'] += 4
                else:
                    err('an escape it does not read: \\%s' % e)
            else:
                out.append(c)

    def key():
        if peek() == '"':
            return string()
        m = re.compile(r'[A-Za-z0-9_-]+').match(text, p['i'])
        if not m:
            err('expected a key')
        p['i'] = m.end()
        return m.group(0)

    def dotted():
        parts = [key()]
        skip(False)
        while peek() == '.':
            p['i'] += 1
            skip(False)
            parts.append(key())
            skip(False)
        return parts

    def put(table, parts, value):
        for part in parts[:-1]:
            table = table.setdefault(part, {})
            if not isinstance(table, dict):
                err('%s is not a table' % part)
        if parts[-1] in table:
            err('%s is set twice' % parts[-1])
        table[parts[-1]] = value

    def value():
        c = peek()
        if c == '"':
            return string()
        if c == '[':
            p['i'] += 1
            items = []
            while True:
                skip(True)
                if peek() == ']':
                    p['i'] += 1
                    return items
                items.append(value())
                skip(True)
                if peek() == ',':
                    p['i'] += 1
                elif peek() != ']':
                    err('expected , or ] in an array')
        if c == '{':
            p['i'] += 1
            table = {}
            skip(False)
            if peek() == '}':
                p['i'] += 1
                return table
            while True:
                skip(False)
                parts = dotted()
                if peek() != '=':
                    err('expected = in an inline table')
                p['i'] += 1
                skip(False)
                put(table, parts, value())
                skip(False)
                if peek() == ',':
                    p['i'] += 1
                elif peek() == '}':
                    p['i'] += 1
                    return table
                else:
                    err('expected , or } in an inline table')
        m = re.compile(r'(true|false|[+-]?[0-9]+)(?=[\s,\]}#]|$)').match(text, p['i'])
        if not m:
            err('a value it does not read')
        p['i'] = m.end()
        word = m.group(1)
        if word in ('true', 'false'):
            return word == 'true'
        return int(word)

    root = {}
    table = root
    while True:
        skip(True)
        if p['i'] >= n:
            return root
        if peek() == '[':
            if text.startswith('[[', p['i']):
                err('arrays of tables are not read')
            p['i'] += 1
            skip(False)
            parts = dotted()
            if peek() != ']':
                err('expected ] after a table name')
            p['i'] += 1
            table = root
            for part in parts:
                table = table.setdefault(part, {})
                if not isinstance(table, dict):
                    err('%s is not a table' % part)
        else:
            parts = dotted()
            if peek() != '=':
                err('expected =')
            p['i'] += 1
            skip(False)
            put(table, parts, value())
        skip(False)
        if p['i'] < n and peek() != '\n':
            err('more on the line than one key = value')


def load_events(path):
    """{event name: (set of details keys, list of summary keys)}, and the apps table, from events.toml."""
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except OSError as e:
        raise Fail('cannot read the event list %s: %s' % (path, e))
    try:
        import tomllib   # Python 3.11+
        parse = tomllib.loads
    except ImportError:
        parse = read_toml
    try:
        doc = parse(raw.decode('utf-8'))
    except ValueError as e:   # tomllib.TOMLDecodeError and UnicodeDecodeError are ValueErrors
        raise Fail('the event list %s does not parse: %s' % (path, e))
    events = {}
    for name, spec in (doc.get('events') or {}).items():
        if not isinstance(spec, dict):
            raise Fail('events.%s in %s is not a table' % (name, path))
        details, summary = spec.get('details') or [], spec.get('summary') or []
        if not all(isinstance(x, list) and all(isinstance(k, str) for k in x) for x in (details, summary)):
            raise Fail('events.%s in %s: details and summary must be lists of names' % (name, path))
        events[name] = (set(details), list(summary))
    return events, doc.get('apps') or {}


# --- a converter ---------------------------------------------------------------------------------------------------

# One new upload, as a converter gets it. modified: the bucket's last-modified time, as R2 writes it.
Upload = collections.namedtuple('Upload', 'key batch day modified data')


def load_converter(path):
    """The app's converter module (docs/agents/events.md, "A converter"), or None without a path."""
    if path is None:
        return None
    if not os.path.isfile(path):
        raise Fail('no converter at %s' % path)
    spec = importlib.util.spec_from_file_location('events_converter', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    groups = getattr(getattr(module, 'KEY', None), 'groupindex', {})
    if 'day' not in groups or 'batch' not in groups:
        raise Fail('%s: KEY must be a compiled pattern with the groups day and batch' % path)
    for name in ('check', 'convert'):
        if not callable(getattr(module, name, None)):
            raise Fail('%s has no %s()' % (path, name))
    return module


def carry(converter, db):
    """Add the uploads the app's own job read before this one to event_batches, so none still in the bucket counts
    twice. Every run: one that job reads after a switch back is known here too."""
    if not hasattr(converter, 'carry'):
        return
    pulled = now().strftime('%Y-%m-%dT%H:%M:%SZ')
    rows = [(key, batch, day, size, sha, 0, 0, 0, 0, 'rejected' if reason else 'stored',
             reason or "stored by the app's own job", pulled)
            for key, batch, day, size, sha, reason in converter.carry(db)]
    with db:
        db.executemany('INSERT OR IGNORE INTO event_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)


# --- the check -----------------------------------------------------------------------------------------------------


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def is_text(v, empty=False):
    return isinstance(v, str) and (empty or v != '') and len(v) <= MAX_TEXT


def check(record, app, platform=None, converted=False):
    """None when the record has the standard's shape for this app, else why not. A converted record may lack what its
    log did not say: tz None, and at 0."""
    if not isinstance(record, dict):
        return 'not a JSON object'
    missing = [c for c in COLUMNS if c not in record]
    extra = sorted(k for k in record if k not in COLUMNS)
    if missing:
        return 'no %s' % ', '.join(missing)
    if extra:
        return 'unknown columns %s' % ', '.join(extra)
    r = record
    tests = (
        ('app', r['app'] == app),
        ('platform', r['platform'] in PLATFORMS and (platform is None or r['platform'] == platform)),
        ('form', r['form'] in FORMS),
        ('version', is_text(r['version'])),
        ('player', r['player'] is None or is_text(r['player'])),
        ('session', is_text(r['session'])),
        ('seq', is_int(r['seq']) and 0 <= r['seq'] < MAX_SEQ),
        ('at', is_int(r['at']) and (0 if converted else 1) <= r['at'] < MAX_AT),
        ('tz', (converted and r['tz'] is None) or (is_int(r['tz']) and -1440 <= r['tz'] <= 1440)),
        ('event', is_text(r['event'])),
        ('screen', r['screen'] is None or is_text(r['screen'], empty=True)),
        ('details', isinstance(r['details'], dict)),
    )
    bad = [name for name, ok in tests if not ok]
    if bad:
        return 'bad %s' % ', '.join(bad)
    try:
        json.dumps(record, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (UnicodeEncodeError, RecursionError):   # half a surrogate pair is JSON, but no database takes it
        return 'text that cannot be stored'
    except ValueError:   # NaN, or 1e999 read as infinity: written back, it is not JSON, and SQL's json_extract fails
        return 'a number that cannot be stored'
    return None


def arrival_day(key, modified, names=KEY):
    """The UTC day an object arrived: the one in its name, else the bucket's last-modified date, else today."""
    m = names.match(key)
    for day in (m.group('day') if m else '', (modified or '')[:10]):
        try:
            return datetime.datetime.strptime(day, '%Y-%m-%d').strftime('%Y-%m-%d')
        except ValueError:
            continue
    return now().strftime('%Y-%m-%d')


def too_old(day):
    """Whether a rejected object that arrived on this day must leave the bucket now."""
    return day <= (now() - datetime.timedelta(days=KEEP_REJECTED_DAYS)).strftime('%Y-%m-%d')


def utc_day(ms):
    return datetime.datetime.fromtimestamp(ms / 1000.0, datetime.timezone.utc).strftime('%Y-%m-%d')


def summary_key(details, keys, cut=False):
    """daily_events.key. cut: a text is cut at MAX_TEXT, as a converted upload has no 64 KB limit and D1 has one a row."""
    said = {k: details.get(k) for k in keys}
    if cut:
        said = {k: v[:MAX_TEXT] if isinstance(v, str) else v for k, v in said.items()}
    return json.dumps(said, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


# --- S3 signing (the telemetry runner's sigv4, with a query string for ListObjectsV2) ---------------------------------


def stamp(t):
    return t.strftime('%Y%m%dT%H%M%SZ')


def quote(s, safe='-_.~'):
    return urllib.parse.quote(s, safe=safe)


def canonical_query(query):
    return '&'.join('%s=%s' % (quote(k), quote(v)) for k, v in sorted(query.items()))


def sigv4(method, host, path, extra, body, key_id, secret_key, region, when, query=None):
    """AWS Signature Version 4 headers for one S3 request (R2 uses region 'auto'). path is already URI-encoded."""
    amzdate = stamp(when)
    day = amzdate[:8]
    payload = hashlib.sha256(body).hexdigest()
    headers = {'host': host, 'x-amz-content-sha256': payload, 'x-amz-date': amzdate}
    headers.update({k.lower(): v for k, v in extra.items()})
    names = sorted(headers)
    canonical = '\n'.join([
        method, path, canonical_query(query or {}),
        ''.join('%s:%s\n' % (h, headers[h].strip()) for h in names),
        ';'.join(names), payload,
    ])
    scope = '%s/%s/s3/aws4_request' % (day, region)
    to_sign = '\n'.join(['AWS4-HMAC-SHA256', amzdate, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = ('AWS4' + secret_key).encode()
    for part in (day, region, 's3', 'aws4_request'):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers['authorization'] = ('AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s'
                                % (key_id, scope, ';'.join(names), signature))
    del headers['host']
    return headers


class R2:
    """The three S3 calls the job makes, against one bucket only."""

    def __init__(self, env, bucket):
        self.bucket = bucket
        self.key_id = env.get('R2_ACCESS_KEY_ID', '').strip()
        self.secret = env.get('R2_SECRET_ACCESS_KEY', '').strip()
        if not self.key_id or not self.secret:
            raise Fail('R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY must both be set')
        endpoint = env.get('R2_ENDPOINT', '').strip()
        if not endpoint:
            account = env.get('R2_ACCOUNT_ID', '').strip()
            if not re.match(r'^[0-9a-f]{32}$', account):
                raise Fail('R2_ACCOUNT_ID must be the 32-character Cloudflare account id')
            endpoint = 'https://' + account + '.r2.cloudflarestorage.com'
        u = urllib.parse.urlsplit(endpoint)
        self.scheme, self.host = u.scheme, u.netloc

    def call(self, method, key='', query=None):
        path = '/' + self.bucket + ('/' + quote(key, safe='/-_.~') if key else '')
        headers = sigv4(method, self.host, path, {}, b'', self.key_id, self.secret, 'auto', now(), query)
        url = '%s://%s%s' % (self.scheme, self.host, path) + ('?' + canonical_query(query) if query else '')
        req = urllib.request.Request(url, method=method, headers=headers)
        what = '%s %s' % (method, key or 'list')
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode(errors='replace')
            if e.code == 404 and method == 'DELETE':
                return 404, b''
            if e.code >= 500 or e.code == 429:
                raise Unreachable('R2 %d on %s: %s' % (e.code, what, body))
            raise Fail('R2 %d on %s: %s' % (e.code, what, body))
        except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
            raise Unreachable('R2 unreachable on %s: %s' % (what, e))

    def list(self, pages):
        """([(key, size, last modified)] under PREFIX, in name order, whether more were left after so many pages)."""
        found, token = [], None
        for _ in range(pages):
            query = {'list-type': '2', 'prefix': PREFIX, 'max-keys': '1000'}
            if token:
                query['continuation-token'] = token
            _, body = self.call('GET', query=query)
            root = ET.fromstring(body)
            for c in root.findall(S3 + 'Contents'):
                found.append((c.findtext(S3 + 'Key'), int(c.findtext(S3 + 'Size') or -1),
                              c.findtext(S3 + 'LastModified')))
            token = root.findtext(S3 + 'NextContinuationToken')
            if root.findtext(S3 + 'IsTruncated') != 'true' or not token:
                return found, False
        return found, True

    def get(self, key):
        return self.call('GET', key)[1]

    def delete(self, key):
        return self.call('DELETE', key)[0]


# --- pull and ack --------------------------------------------------------------------------------------------------


def out_dir(env):
    out = env.get('TELEMETRY_OUT', '').strip()
    if not out:
        raise Fail('TELEMETRY_OUT is not set')
    os.makedirs(out, exist_ok=True)
    return out


def keep(out, sub, key, data, names=KEY):
    if not names.match(key):   # someone else's name: never a path of its own
        key = 'unnamed/' + hashlib.sha256(key.encode('utf-8', 'replace')).hexdigest()
    path = os.path.join(out, sub, *key.split('/'))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


def printable(why):
    """A reason that quotes the upload's own names, short, and as text a database and a terminal take."""
    why = why.encode('utf-8', 'backslashreplace').decode('utf-8')
    return why if len(why) <= MAX_TEXT else why[:MAX_TEXT] + '…'


def read_lines(data, app, platform):
    """([good records], [(line number, reason)], line count); a body that is not UTF-8 is one reason for line 0."""
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as e:
        return [], [(0, 'not UTF-8: %s' % e)], 0
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    good, bad = [], []
    for n, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            bad.append((n, 'not JSON'))
            continue
        why = check(record, app, platform)
        if why:
            bad.append((n, printable(why)))
        else:
            good.append(record)
    return good, bad, len(lines)


class Counts:
    def __init__(self):
        self.events = 0
        self.unlisted = {}   # 'event' or 'event.key' -> count

    def note(self, name):
        self.unlisted[name] = self.unlisted.get(name, 0) + 1


def store(records, received, events_db, data_db, listed, counts, converted=False):
    """Store the records not stored yet this run and count them; returns how many were new. received: the day their
    object arrived. A converter's own details keys start with _ and are in no event list, so they are not named."""
    added = 0
    days = set()
    for r in records:
        # A screen.view is counted by `to`. Isopix and Orbit send only `from`: the record's screen is already the new one.
        if r['event'] == 'screen.view' and r['details'].get('to') is None and r['screen']:
            r = dict(r, details=dict(r['details'], to=r['screen']))
        details = json.dumps(r['details'], sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        cur = events_db.execute('INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                                tuple(r[c] if c != 'details' else details for c in COLUMNS) + (received,))
        if cur.rowcount != 1:
            continue
        added += 1
        spec = listed.get(r['event'])
        if spec is None:
            counts.note(r['event'])
            summary = []
        else:
            summary = spec[1]
            for k in sorted(r['details']):
                if k not in spec[0] and not (converted and k.startswith('_')):
                    counts.note('%s.%s' % (r['event'], k))
        day = utc_day(r['at'])
        data_db.execute(
            'INSERT INTO daily_events VALUES (?, ?, ?, ?, ?, ?, ?, 1) '
            'ON CONFLICT (day, app, platform, form, version, event, key) DO UPDATE SET n = n + 1',
            (day, r['app'], r['platform'], r['form'], r['version'], r['event'],
             summary_key(r['details'], summary, converted)))
        if r['player']:
            played = min(day, received)   # a date after the arrival is a wrong clock's
            days.add(played)
            data_db.execute('INSERT OR IGNORE INTO day_players VALUES (?, ?, ?, ?, ?)',
                            (played, r['app'], r['platform'], r['form'], r['player']))
    for day in sorted(days):
        # never lower: day_players loses a day after a year, and an upload can still come for it
        data_db.execute('INSERT INTO daily_players SELECT day, app, platform, form, COUNT(*) '
                        'FROM day_players WHERE day = ? GROUP BY day, app, platform, form '
                        'ON CONFLICT (day, app, platform, form) DO UPDATE SET players = MAX(players, excluded.players)',
                        (day,))
    counts.events += added
    return added


def pull(env, app, bucket, events_path, converter=None):
    listed, apps = load_events(events_path)
    platform = (apps.get(app) or {}).get('platform') if isinstance(apps.get(app), dict) else None
    out = out_dir(env)
    r2 = R2(env, bucket)
    data_db = sqlite3.connect(os.path.join(out, 'data.sqlite3'))
    events_db = sqlite3.connect(os.path.join(out, 'events.sqlite3'))
    try:
        data_db.executescript(DATA_DDL)
        let_hashes_go(data_db)
        # a converted event may have no tz
        events_db.executescript(EVENTS_DDL.replace('tz       INTEGER NOT NULL', 'tz       INTEGER') if converter
                                else EVENTS_DDL)
        if converter:
            carry(converter, data_db)
        manifest = run_pull(r2, out, app, bucket, listed, platform, data_db, events_db, converter)
    finally:
        data_db.close()
        events_db.close()
    tmp = os.path.join(out, 'manifest.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
        f.write('\n')
    os.replace(tmp, os.path.join(out, 'manifest.json'))
    return 0


def let_hashes_go(db):
    """An archive made when event_batches.sha256 was NOT NULL gets today's table, rows unchanged."""
    if any(c[1] == 'sha256' and c[3] for c in db.execute('PRAGMA table_info(event_batches)')):
        db.executescript('BEGIN; ALTER TABLE event_batches RENAME TO event_batches_old;' + DATA_DDL +
                         'INSERT INTO event_batches SELECT * FROM event_batches_old; DROP TABLE event_batches_old; COMMIT;')


def run_pull(r2, out, app, bucket, listed, platform, data_db, events_db, converter=None):
    names = converter.KEY if converter else KEY
    stored = {row[0]: row[1:] for row in data_db.execute(
        'SELECT key, batch, sha256, status, reason, lines FROM event_batches')}
    by_batch = {}
    # Uploads a converter refused whole: nothing of theirs is stored, so they hold no batch id, and are checked again
    # every run, as a corrected converter may take them.
    refused = {key for key, row in stored.items() if converter and row[2] == 'rejected' and not row[4]}
    for key, (batch, sha, status, _, _) in stored.items():
        if status not in ('duplicate', 'short') and batch and key not in refused:
            by_batch.setdefault(batch, (key, sha))
    objects, unlisted = r2.list(MAX_PAGES)
    modified_at = {key or '': modified for key, _, modified in objects}
    objects = [(key or '', size, arrival_day(key or '', modified, names)) for key, size, modified in objects]
    fresh = [o for o in objects if o[0] not in stored]
    known = [o for o in objects if o[0] in stored]
    # Known ones to read again, those that must go first.
    looks = sorted((not too_old(day), key) for key, _, day in known
                   if stored[key][2] == 'short' or key in refused or (stored[key][2] == 'rejected' and too_old(day)))
    looks = {key for _, key in looks[:MAX_OBJECTS]}
    pulled = now().strftime('%Y-%m-%dT%H:%M:%SZ')
    delete, left, expired, counts = [], [], [], Counts()
    new = again = 0
    waiting = []   # a converter's: (Upload, sha256), converted together once every object is read

    def record(key, batch, day, data, sha, status, reason, lines=(0, 0, 0, 0)):
        data_db.execute('INSERT OR REPLACE INTO event_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (key, batch, day, len(data), sha) + tuple(lines) + (status, reason, pulled))

    def reject(key, day, size, sha, reason, seen=True):
        """A rejected object stays in the bucket, named every run, until it is KEEP_REJECTED_DAYS old."""
        o = {'key': key, 'sha256': sha, 'bytes': size, 'arrived': day, 'reason': reason}
        if too_old(day) and seen:   # one this run did not read waits for a run that does
            expired.append(o)
            delete.append(dict(o, stored='rejected'))
        else:
            left.append(o)

    def refuse(key, batch, day, data, sha, reason):
        """An object rejected whole: recorded and copied, once for the same bytes."""
        was = stored.get(key, (None,) * 5)
        same = was[2] == 'rejected' and was[1] == sha
        if not (same and was[3] == reason):
            with data_db:
                record(key, batch, day, data, sha, 'rejected', reason)
        if not same:
            keep(out, 'raw/rejected', key, data, names)
        reject(key, day, len(data), sha, reason)

    def settle(key, batch, day, data, sha, good, bad, n, what='line'):
        """Store an object's good records and say what became of it; returns 1 when it is stored whole."""
        reason = None
        if bad:
            shown = '; '.join('%s %d: %s' % ((what,) + b) for b in bad[:3])
            reason = '%d bad %s%s (%s)' % (len(bad), what, '' if len(bad) == 1 else 's', shown)
        with data_db:
            added = store(good, day, events_db, data_db, listed, counts, converter is not None)
            record(key, batch, day, data, sha, 'rejected' if bad else 'stored', reason, (n, len(good), added, len(bad)))
            events_db.commit()
        if bad:
            keep(out, 'raw/rejected', key, data, names)
            reject(key, day, len(data), sha, reason)
            return 0
        keep(out, 'raw', key, data, names)
        delete.append({'key': key, 'sha256': sha, 'bytes': len(data), 'stored': 'this run'})
        return 1

    for key, size, day in fresh[:MAX_OBJECTS] + known:
        m = names.match(key)
        batch = m.group('batch') if m else ''
        if key in stored:
            _, sha, status, reason, _ = stored[key]
            if status not in ('rejected', 'short'):
                delete.append({'key': key, 'sha256': sha, 'bytes': size, 'stored': 'earlier run'})
                again += 1
                continue
            if key not in looks:
                reject(key, day, size, sha, reason, seen=False)
                continue
            if status == 'rejected' and key not in refused:
                # the last look: what goes is what was read, or a copy of it is kept first
                data = r2.get(key)
                was, sha = sha, hashlib.sha256(data).hexdigest()
                if sha != was:
                    keep(out, 'raw/rejected', key, data, names)
                    reason = '%s; other bytes than when it was first read' % reason
                reject(key, day, size, sha, reason)
                continue
        data = r2.get(key)
        sha = hashlib.sha256(data).hexdigest()
        if len(data) != size:   # a later run reads it again; a copy is kept only when it goes
            reason = 'got %d bytes, the listing said %d' % (len(data), size)
            with data_db:
                record(key, batch, day, data, sha, 'short', reason)
            if too_old(day):
                keep(out, 'raw/rejected', key, data, names)
            reject(key, day, len(data), sha, reason)
            continue
        if not m or (batch in by_batch and (by_batch[batch][1] or sha) != sha):
            reason = ('batch id of %s, with other bytes' % by_batch[batch][0] if m
                      else 'not named as the Worker names objects')
            refuse(key, batch, day, data, sha, reason)
            continue
        if batch in by_batch:
            first = by_batch[batch][0]
            with data_db:
                record(key, batch, day, data, sha, 'duplicate', 'a copy of %s' % first)
            delete.append({'key': key, 'sha256': sha, 'bytes': len(data), 'stored': 'copy of ' + first})
            continue
        if converter:
            reason = converter.check(key, data)
            if reason:
                refuse(key, batch, day, data, sha, printable(reason))
                continue
            waiting.append((Upload(key, batch, day, modified_at[key], data), sha))
        else:
            good, bad, nlines = read_lines(data, app, platform)
            new += settle(key, batch, day, data, sha, good, bad, nlines)
        by_batch[batch] = (key, sha)
    if waiting:
        made = {u.key: ([], []) for u, _ in waiting}
        with data_db:   # the converter's own tables change with it
            for key, r in converter.convert([u for u, _ in waiting], data_db):
                good, bad = made[key]
                why = check(r, app, platform, converted=True)
                if why:
                    bad.append((len(good) + len(bad) + 1, printable(why)))
                else:
                    good.append(r)
        for u, sha in waiting:
            good, bad = made[u.key]
            new += settle(u.key, u.batch, u.day, u.data, sha, good, bad, len(good) + len(bad), 'event')
    print('⬇️  %s: %d objects listed, %d new (%d events), %d stored by an earlier run, %d left in the bucket'
          % (bucket, len(objects), new, counts.events, again, len(left)))
    for o in left:
        print('⚠️  left %s: %s' % (o['key'], o['reason']))
    for o in expired:
        print('🗑️  rejected and past %d days, so it goes with this run\'s ack: %s: %s'
              % (KEEP_REJECTED_DAYS, o['key'], o['reason']))
    for name in sorted(counts.unlisted):
        print('📋 not in the event list: %s (%d)' % (name, counts.unlisted[name]))
    if len(fresh) > MAX_OBJECTS:
        print('⏳ stopped at %d new objects: %d more wait for the next run' % (MAX_OBJECTS, len(fresh) - MAX_OBJECTS))
    if unlisted:
        print('⚠️  stopped listing at %d names: the bucket holds more, and new ones may be among them' % len(objects))
    return {'bucket': bucket, 'app': app, 'pulled': pulled, 'events': counts.events,
            'unlisted': counts.unlisted, 'delete': delete, 'left': left}


def may_delete(o, names=KEY):
    """Whether a manifest entry is one pull writes: an object of the Worker's, or a rejected one past its days."""
    key = o.get('key') if isinstance(o, dict) else None
    if not isinstance(key, str):
        return False
    if names.match(key):
        return True
    arrived = o.get('arrived')
    return (key.startswith(PREFIX) and o.get('stored') == 'rejected' and isinstance(arrived, str)
            and re.match(r'^\d{4}-\d{2}-\d{2}$', arrived) is not None and too_old(arrived))


def ack(env, bucket, converter=None):
    names = converter.KEY if converter else KEY
    out = out_dir(env)
    try:
        with open(os.path.join(out, 'manifest.json')) as f:
            manifest = json.load(f)
    except (OSError, ValueError) as e:
        raise Fail('no readable manifest.json in %s: %s' % (out, e))
    if manifest.get('bucket') != bucket:
        raise Fail('manifest.json names bucket %r, not %s' % (manifest.get('bucket'), bucket))
    listed = manifest.get('delete', [])
    bad = [o for o in listed if not may_delete(o, names)]
    if bad:
        raise Fail('manifest.json lists keys the Worker never writes, so nothing was deleted: %s' % bad[:5])
    keys = [o['key'] for o in listed]
    r2 = R2(env, bucket)
    gone = 0
    for k in keys:
        if r2.delete(k) != 404:
            gone += 1
    print('🧹 %s: %d of %d objects deleted%s' % (bucket, gone, len(keys),
                                                ', %d already gone' % (len(keys) - gone) if gone < len(keys) else ''))
    return 0


class Usage(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage(message)


def main(argv, env=None):
    env = os.environ if env is None else env
    parser = Parser(prog='events_job.py', description='The telemetry runner job for event batches in R2.')
    sub = parser.add_subparsers(dest='cmd')
    p = sub.add_parser('pull')
    p.add_argument('--app', required=True, dest='app_name')
    p.add_argument('--bucket', required=True)
    p.add_argument('--events', default=DEFAULT_EVENTS)
    p.add_argument('--converter')
    a = sub.add_parser('ack')
    a.add_argument('--bucket', required=True)
    a.add_argument('--converter')
    try:
        args = parser.parse_args(argv[1:])
        if not args.cmd:
            raise Usage('pull or ack')
        if not re.match(r'^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$', args.bucket):
            raise Usage('%r is not an R2 bucket name' % args.bucket)
    except Usage as e:
        sys.stderr.write(__doc__ + '\n🛑 %s\n' % e)
        return 2
    try:
        converter = load_converter(args.converter)
        if args.cmd == 'pull':
            return pull(env, args.app_name, args.bucket, args.events, converter)
        return ack(env, args.bucket, converter)
    except Unreachable as e:
        print('📵 %s' % e, file=sys.stderr)
        return UNREACHABLE
    except (Fail, ValueError, sqlite3.Error, ET.ParseError, OSError) as e:
        print('❌ %s' % e, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
