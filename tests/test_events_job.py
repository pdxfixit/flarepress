"""tools/events_job.py, the telemetry runner's job for event batches in R2.

The R2 here is a stand-in: a small S3 server on 127.0.0.1 holding objects in memory. It checks every request's
signature with events_job.sigv4, answers ListObjectsV2 two objects a page, and counts each call, so the job runs as
it would against Cloudflare. The job runs in this process, with its clock (events_job.now) at self.now. Stdlib only,
Python 3.8+.
"""
import contextlib
import datetime
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOB = os.path.join(ROOT, 'tools', 'events_job.py')
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import events_job as job  # noqa: E402

KEY_ID, SECRET = 'test-key-id', 'test-secret'
BUCKET = 'isopix-events'
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 10, 18, 9, 0, tzinfo=UTC)   # three days after most objects here arrived
PAGE = 2   # the stand-in's page size, so a listing always pages

# The event list's shapes, as the telemetry repo's events.toml writes them.
EVENTS_TOML = '''# a comment
[apps.isopix]
platform = "web"   # trailing comment
forms = ["phone", "tablet", "desktop"]
backlog = "pdxfixit/isopix TODO.md"

[apps.orbit]
platform = "android"
forms = ["watch"]

[events."app.open"]
category = "lifecycle"
why = "How often each app \\"starts\\""
details = ["first_run", "vw", "vh"]
summary = ["first_run"]
apps = ["isopix", "orbit"]

[events."control.use"]
category = "controls"
details = [
  "control", "group",   # where it sits
  "layout", "input",
]
summary = ["control", "layout"]
apps = ["isopix"]
skip = { orbit = "no toolbar", other = "x" }

[events."screen.view"]
details = ["from", "to"]
summary = []
apps = ["isopix"]
'''


def record(seq, event='control.use', session='s-1', player='p-1', at=1792022400000, **details):
    """A record as events-client.js sends it; at is 2026-10-15 00:00 UTC."""
    return {'app': 'isopix', 'platform': 'web', 'form': 'phone', 'version': '1.2.3', 'player': player,
            'session': session, 'seq': seq, 'at': at, 'tz': -420, 'event': event, 'screen': 'canvas',
            'details': details}


def body(*records):
    return ''.join(json.dumps(r) + '\n' for r in records).encode('utf-8')


def okey(batch, day='2026-10-15'):
    return 'v1/%s/%s.jsonl' % (day, batch)


# built from parts: tests/test_public.py reads any whole UUID as an account id
B1, B2, B3, B4 = ('-'.join(['0b9e4c2a', '7d31', '4f5e', '9a8b', '1c2d3e4f5a6%d' % n]) for n in (1, 2, 3, 4))


class FakeR2(http.server.BaseHTTPRequestHandler):
    objects = {}
    calls = []
    fail_with = None

    def log_message(self, *args):
        pass

    def answer(self, code, data=b''):
        self.send_response(code)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def signed(self, path, query):
        when = datetime.datetime.strptime(self.headers['x-amz-date'], '%Y%m%dT%H%M%SZ').replace(
            tzinfo=datetime.timezone.utc)
        want = job.sigv4(self.command, self.headers['host'], path, {}, b'', KEY_ID, SECRET, 'auto', when, query)
        return self.headers.get('authorization') == want['authorization']

    def route(self):
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        if FakeR2.fail_with:
            return self.answer(FakeR2.fail_with)
        if not self.signed(url.path, query):
            return self.answer(403, b'<Error><Code>SignatureDoesNotMatch</Code></Error>')
        bucket, _, k = urllib.parse.unquote(url.path).lstrip('/').partition('/')
        if bucket != BUCKET:
            return self.answer(404)
        FakeR2.calls.append((self.command, k or 'list'))
        if self.command == 'GET' and not k:
            return self.answer(200, self.listing(query))
        if self.command == 'GET':
            return self.answer(200, FakeR2.objects[k]) if k in FakeR2.objects else self.answer(404)
        if self.command == 'DELETE':
            if k not in FakeR2.objects:
                return self.answer(404)
            del FakeR2.objects[k]
            return self.answer(204)
        return self.answer(405)

    def listing(self, query):
        keys = sorted(k for k in FakeR2.objects if k.startswith(query.get('prefix', '')))
        start = int(query.get('continuation-token', '0'))
        size = min(PAGE, int(query.get('max-keys', '1000')))
        page = keys[start:start + size]
        more = start + size < len(keys)
        xml = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
               '<IsTruncated>%s</IsTruncated>' % ('true' if more else 'false')]
        if more:
            xml.append('<NextContinuationToken>%d</NextContinuationToken>' % (start + size))
        for k in page:
            xml.append('<Contents><Key>%s</Key><Size>%d</Size><LastModified>2026-10-15T06:30:00.000Z</LastModified>'
                       '</Contents>' % (escape(k), len(FakeR2.objects[k])))
        xml.append('</ListBucketResult>')
        return ''.join(xml).encode()

    do_GET = do_DELETE = route


class JobBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeR2)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.endpoint = 'http://127.0.0.1:%d' % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeR2.objects, FakeR2.calls, FakeR2.fail_with = {}, [], None
        self.now = NOW
        self.dir = tempfile.mkdtemp(prefix='events-job.')
        self.out = os.path.join(self.dir, 'out')
        self.events = os.path.join(self.dir, 'events.toml')
        with open(self.events, 'w') as f:
            f.write(EVENTS_TOML)
        FakeR2.objects[okey(B1)] = body(
            record(0, 'app.open', first_run=True, vw=390),
            record(1, control='pencil', group='tools', layout='rail', input='touch'),
            record(2, control='pencil', group='tools', layout='rail', input='touch'))
        FakeR2.objects[okey(B2)] = body(
            record(0, session='s-2', player='p-2', control='pencil', group='tools', layout='rail', input='touch'),
            record(1, 'screen.view', session='s-2', player='p-2', at=1792022400000 - 1, **{'from': 'home'}))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def env(self, **extra):
        e = {'PATH': os.environ.get('PATH', ''), 'TELEMETRY_OUT': self.out, 'TELEMETRY_JOB': 'isopix-events',
             'TELEMETRY_SINCE': '', 'R2_ACCESS_KEY_ID': KEY_ID, 'R2_SECRET_ACCESS_KEY': SECRET,
             'R2_ENDPOINT': self.endpoint}
        e.update(extra)
        return e

    def run_job(self, *args, **extra):
        argv = list(args)
        if argv[0] == 'pull':
            argv += ['--app', 'isopix']
            if '--events' not in argv:
                argv += ['--events', self.events]
        if '--bucket' not in argv:
            argv += ['--bucket', BUCKET]
        out = io.StringIO()
        with mock.patch.object(job, 'now', lambda: self.now), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = job.main([JOB] + argv, self.env(**extra))
        return code, out.getvalue()

    def query(self, sql, db='data.sqlite3', args=()):
        c = sqlite3.connect(os.path.join(self.out, db))
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def manifest(self):
        with open(os.path.join(self.out, 'manifest.json')) as f:
            return json.load(f)

    def seed_next_run(self):
        """A second run's folder, seeded with this run's data.sqlite3 as the runner does."""
        seeded = os.path.join(self.dir, 'next')
        os.makedirs(seeded)
        shutil.copy(os.path.join(self.out, 'data.sqlite3'), os.path.join(seeded, 'data.sqlite3'))
        self.out = seeded


class JobTest(JobBase):
    def test_pull_writes_events_summaries_players_raw_and_a_manifest(self):
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertIn('2 new (5 events)', out)
        rows = self.query('SELECT app, session, seq, event, details, player FROM events ORDER BY session, seq',
                          'events.sqlite3')
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0][:4], ('isopix', 's-1', 0, 'app.open'))
        self.assertEqual(json.loads(rows[0][4]), {'first_run': True, 'vw': 390})
        self.assertEqual(
            self.query('SELECT day, app, platform, form, version, event, key, n FROM daily_events ORDER BY day, event'),
            [('2026-10-14', 'isopix', 'web', 'phone', '1.2.3', 'screen.view', '{}', 1),
             ('2026-10-15', 'isopix', 'web', 'phone', '1.2.3', 'app.open', '{"first_run":true}', 1),
             ('2026-10-15', 'isopix', 'web', 'phone', '1.2.3', 'control.use', '{"control":"pencil","layout":"rail"}', 3)])
        self.assertEqual(self.query('SELECT day, player FROM day_players ORDER BY day, player'),
                         [('2026-10-14', 'p-2'), ('2026-10-15', 'p-1'), ('2026-10-15', 'p-2')])
        self.assertEqual(self.query('SELECT day, app, platform, form, players FROM daily_players ORDER BY day'),
                         [('2026-10-14', 'isopix', 'web', 'phone', 1), ('2026-10-15', 'isopix', 'web', 'phone', 2)])
        for k in (okey(B1), okey(B2)):
            with open(os.path.join(self.out, 'raw', *k.split('/')), 'rb') as f:
                self.assertEqual(f.read(), FakeR2.objects[k], 'the raw object is kept byte for byte')
        m = self.manifest()
        self.assertEqual((m['bucket'], m['app'], m['events']), (BUCKET, 'isopix', 5))
        self.assertEqual(sorted(o['key'] for o in m['delete']), [okey(B1), okey(B2)])
        self.assertEqual(m['left'], [])
        self.assertEqual(len(FakeR2.objects), 2, 'pull deletes nothing')

    def test_every_table_is_one_the_runner_takes(self):
        self.run_job('pull')
        for db in ('data.sqlite3', 'events.sqlite3'):
            c = sqlite3.connect(os.path.join(self.out, db))
            try:
                for name, sql in c.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"):
                    self.assertRegex(name, r'^[A-Za-z_][A-Za-z0-9_]*$')
                    self.assertNotIn('WITHOUT ROWID', sql.upper())
                    info = c.execute('PRAGMA table_info("%s")' % name).fetchall()
                    self.assertTrue(any(r[5] for r in info), '%s has a primary key' % name)
                    self.assertNotIn('_changed', [r[1] for r in info])
                    self.assertLess(len(info), 99)
            finally:
                c.close()
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE type = 'table'", 'events.sqlite3'),
                         [('events',)])

    def test_a_second_run_adds_its_counts_and_recounts_players(self):
        self.run_job('pull')
        self.run_job('ack')
        self.seed_next_run()
        FakeR2.objects[okey(B3)] = body(
            record(0, session='s-3', player='p-3', control='pencil', group='tools', layout='rail', input='touch'),
            record(1, session='s-3', player='p-1', control='pencil', group='tools', layout='rail', input='touch'))
        FakeR2.calls = []
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(5,)])
        self.assertEqual(self.query("SELECT players FROM daily_players WHERE day = '2026-10-15'"), [(3,)])
        self.assertEqual(self.query('SELECT COUNT(*) FROM events', 'events.sqlite3'), [(2,)],
                         "events.sqlite3 holds this run's events only")
        self.assertEqual([c for c in FakeR2.calls if c[0] == 'GET' and c[1] != 'list'], [('GET', okey(B3))])

    def test_repull_without_ack_downloads_and_counts_nothing_twice(self):
        self.run_job('pull')
        self.seed_next_run()
        FakeR2.calls = []
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual([c for c in FakeR2.calls if c[1] != 'list'], [])
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(3,)])
        self.assertEqual(sorted(o['key'] for o in self.manifest()['delete']), [okey(B1), okey(B2)],
                         'listed for deletion again')
        self.assertEqual(self.query('SELECT COUNT(*) FROM events', 'events.sqlite3'), [(0,)])

    def test_a_batch_retried_across_midnight_is_counted_once_and_its_copy_deleted(self):
        FakeR2.objects[okey(B1, day='2026-10-16')] = FakeR2.objects[okey(B1)]
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(3,)])
        self.assertIn(okey(B1, day='2026-10-16'), [o['key'] for o in self.manifest()['delete']])
        self.assertEqual(self.query('SELECT status FROM event_batches WHERE key = ?', args=(okey(B1, '2026-10-16'),)),
                         [('duplicate',)])
        # and in a later run, after the original was stored and acked
        self.run_job('ack')
        self.seed_next_run()
        FakeR2.objects[okey(B2, day='2026-10-17')] = body(
            record(0, session='s-2', player='p-2', control='pencil', group='tools', layout='rail', input='touch'),
            record(1, 'screen.view', session='s-2', player='p-2', at=1792022400000 - 1, **{'from': 'home'}))
        self.run_job('pull')
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(3,)])
        self.assertEqual([o['key'] for o in self.manifest()['delete']], [okey(B2, day='2026-10-17')])

    def test_a_late_upload_never_lowers_the_count_of_a_day_whose_players_are_gone(self):
        self.run_job('pull')
        self.run_job('ack')
        self.seed_next_run()
        day = "SELECT players FROM daily_players WHERE day = '2026-10-15'"
        self.assertEqual(self.query(day), [(2,)])
        c = sqlite3.connect(os.path.join(self.out, 'data.sqlite3'))
        c.execute('DELETE FROM day_players')   # what the telemetry runner does after a year
        c.commit()
        c.close()
        FakeR2.objects[okey(B3, day='2027-11-02')] = body(record(0, session='s-3', player='p-3', control='pencil'))
        self.now = datetime.datetime(2027, 11, 2, 9, tzinfo=UTC)
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.query(day), [(2,)])

    def test_a_batch_whose_hash_was_blanked_is_still_counted_once(self):
        """The telemetry runner blanks a hash after a year: null, or '' where the column was still NOT NULL."""
        self.run_job('pull')
        self.run_job('ack')
        for day, blank in (('2027-11-02', None), ('2027-11-03', '')):
            with self.subTest(blank=blank):
                self.out, was = os.path.join(self.dir, 'run-' + day), self.out
                os.makedirs(self.out)
                shutil.copy(os.path.join(was, 'data.sqlite3'), self.out)
                c = sqlite3.connect(os.path.join(self.out, 'data.sqlite3'))
                c.execute('UPDATE event_batches SET sha256 = ?', (blank,))
                c.commit()
                c.close()
                FakeR2.objects = {okey(B1, day=day): body(record(1, control='pencil', layout='rail'))}
                self.now = datetime.datetime.strptime(day, '%Y-%m-%d').replace(hour=9, tzinfo=UTC)
                code, out = self.run_job('pull')
                self.assertEqual(code, 0, out)
                self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(3,)])
                self.assertEqual(self.query('SELECT status FROM event_batches WHERE key = ?', args=(okey(B1, day=day),)),
                                 [('duplicate',)])
                self.assertEqual([o['key'] for o in self.manifest()['delete']], [okey(B1, day=day)])
                self.assertEqual(self.manifest()['left'], [])

    def test_an_archive_whose_hashes_could_not_be_blanked_is_brought_up_to_date(self):
        self.run_job('pull')
        self.run_job('ack')
        self.seed_next_run()
        new = re.search(r'CREATE TABLE IF NOT EXISTS event_batches .*?\n\);', job.DATA_DDL, re.S).group()
        old = re.sub(r'sha256   TEXT,', 'sha256   TEXT NOT NULL,', new)
        self.assertNotEqual(old, new)
        c = sqlite3.connect(os.path.join(self.out, 'data.sqlite3'))
        rows = c.execute('SELECT * FROM event_batches ORDER BY key').fetchall()
        c.executescript('DROP TABLE event_batches;' + old)
        c.executemany('INSERT INTO event_batches VALUES (%s)' % ', '.join('?' * 12), rows)
        c.commit()
        c.close()
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.query('SELECT * FROM event_batches ORDER BY key'), rows)
        self.assertEqual([c[3] for c in self.query('PRAGMA table_info(event_batches)') if c[1] == 'sha256'], [0])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name LIKE '%_old'"), [])

    def left_and_gone(self, day):
        """({key: reason} left in the bucket, {key: reason} listed for deletion as rejected) by a pull on that day, and
        its output. The run's folder starts from the one before, as the runner seeds it."""
        if os.path.exists(os.path.join(self.out, 'data.sqlite3')):
            was = self.out
            self.out = os.path.join(self.dir, 'run-%d' % len(os.listdir(self.dir)))
            os.makedirs(self.out)
            shutil.copy(os.path.join(was, 'data.sqlite3'), self.out)
        self.now = datetime.datetime(2026, *day, tzinfo=UTC)
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        m = self.manifest()
        return ({o['key']: o['reason'] for o in m['left']},
                {o['key']: o['reason'] for o in m['delete'] if o['stored'] == 'rejected'}, out)

    def kept(self):
        """The files of this run's raw/rejected folder, by path under it."""
        top = os.path.join(self.out, 'raw', 'rejected')
        return sorted(os.path.relpath(os.path.join(d, f), top) for d, _, files in os.walk(top) for f in files)

    def test_a_rejected_object_goes_30_days_after_it_arrived(self):
        reused, stray = okey(B1, day='2026-10-16'), 'v1/../stray.txt'
        FakeR2.objects = {okey(B1): FakeR2.objects[okey(B1)], reused: body(record(9)), stray: b'not a batch',
                          okey(B3): body(record(3, control='eraser')) + b'not json\n', okey(B4): b'\xff\xfe\n'}
        left, gone, out = self.left_and_gone((10, 18))
        self.assertEqual((sorted(left), gone), (sorted([reused, stray, okey(B3), okey(B4)]), {}))
        self.assertEqual(self.kept(), sorted([reused, okey(B3), okey(B4),
                                              'unnamed/' + hashlib.sha256(stray.encode()).hexdigest()]),
                         'each is copied once, and a name the Worker never writes makes no path')
        self.assertEqual(self.query("SELECT player, received FROM events WHERE seq = 3", 'events.sqlite3'),
                         [('p-1', '2026-10-15')], 'the good line is stored')
        self.run_job('ack')
        self.assertEqual(sorted(FakeR2.objects), sorted([reused, stray, okey(B3), okey(B4)]))

        left, gone, out = self.left_and_gone((11, 13))   # 29 days on
        self.assertEqual((len(left), gone, self.kept()), (4, {}, []), 'still there, named, and copied no second time')
        self.assertIn('left %s: 1 bad line' % okey(B3), out)

        left, gone, out = self.left_and_gone((11, 14))   # 30 days on: the 15th's go, by the name or the bucket's date
        self.assertEqual((sorted(left), sorted(gone)), ([reused], sorted([stray, okey(B3), okey(B4)])))
        for k in gone:
            self.assertIn('rejected and past 30 days, so it goes with this run\'s ack: %s: ' % k, out)
        self.assertEqual(self.kept(), [], 'the bytes are those of the first read, so no new copy')
        self.assertEqual(len(FakeR2.objects), 4, 'pull deletes nothing')
        code, out = self.run_job('ack')
        self.assertEqual((code, sorted(FakeR2.objects)), (0, [reused]), out)
        self.left_and_gone((11, 15))
        self.run_job('ack')
        self.assertEqual(FakeR2.objects, {})
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use' ORDER BY n"), [(1,), (2,)],
                         'nothing was counted twice on the way')

    def test_a_rejected_object_first_read_late_is_copied_and_goes_the_same_run(self):
        FakeR2.objects = {okey(B3): body(record(3)) + b'not json\n'}
        left, gone, out = self.left_and_gone((12, 29))
        self.assertEqual((left, list(gone), self.kept()), ({}, [okey(B3)], [okey(B3)]))
        self.assertEqual(self.query('SELECT COUNT(*) FROM events', 'events.sqlite3'), [(1,)])

    def test_a_rejected_object_that_changed_since_is_copied_before_it_goes(self):
        FakeR2.objects = {okey(B3): b'not json\n'}
        self.left_and_gone((10, 18))
        FakeR2.objects[okey(B3)] = b'not json either\n'
        self.assertEqual(self.kept(), [okey(B3)])
        _, gone, _ = self.left_and_gone((11, 20))
        self.assertIn('other bytes than when it was first read', gone[okey(B3)])
        with open(os.path.join(self.out, 'raw', 'rejected', *okey(B3).split('/')), 'rb') as f:
            self.assertEqual(f.read(), b'not json either\n')

    def test_an_upload_no_database_takes_is_rejected_not_a_failed_run_every_day(self):
        half = body(record(0)).replace(b'"canvas"', b'"\\ud83d"')   # half an emoji: JSON, but not UTF-8
        deep = body(record(1)).replace(b'"details": {}', b'"details": {"a": ' + b'[' * 30000 + b']' * 30000 + b'}')
        FakeR2.objects = {okey(B3): half + body(dict(record(2), seq=2 ** 63)) + deep + body(record(3))}
        left, _, out = self.left_and_gone((10, 18))
        self.assertIn('3 bad lines (line 1: text that cannot be stored; line 2: bad seq; line 3: not JSON', left[okey(B3)])
        self.assertEqual(self.query('SELECT seq FROM events', 'events.sqlite3'), [(3,)])

    def test_a_column_name_no_database_takes_is_rejected_not_a_failed_run_every_day(self):
        FakeR2.objects[okey(B3)] = body(record(7, session='s-3'), dict(record(8, session='s-3'), **{'\ud800': 1}))
        FakeR2.objects[okey(B4)] = body(dict(record(9, session='s-4'), **{'c' * 60000: 1}))
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        reasons = {o['key']: o['reason'] for o in self.manifest()['left']}
        self.assertEqual(reasons[okey(B3)], '1 bad line (line 2: unknown columns \\ud800)')
        self.assertLess(len(reasons[okey(B4)]), 300)
        self.assertEqual(self.query('SELECT status, added FROM event_batches WHERE key = ?', args=(okey(B3),)),
                         [('rejected', 1)])
        self.assertEqual(len(self.manifest()['delete']), 2, 'the other uploads are stored')

    def test_a_player_on_a_device_whose_clock_is_ahead_is_filed_the_day_the_upload_arrived(self):
        far = 253402300799999   # the last ms of the year 9999
        day = 86400000
        FakeR2.objects = {okey(B3): body(record(0, player='p-far', at=far), record(1, player='p-next', at=1792022400000 + day),
                                         record(2, player='p-same', at=1792022400000 + day - 1),
                                         record(3, player='p-past', at=1792022400000 - 400 * day))}
        self.assertEqual(self.run_job('pull')[0], 0)
        self.assertEqual(self.query('SELECT player, day FROM day_players ORDER BY day, player'),
                         [('p-past', '2025-09-10'), ('p-far', '2026-10-15'), ('p-next', '2026-10-15'),
                          ('p-same', '2026-10-15')])
        self.assertEqual(self.query('SELECT day, players FROM daily_players ORDER BY day'),
                         [('2025-09-10', 1), ('2026-10-15', 3)])
        self.assertEqual(self.query('SELECT at, received FROM events WHERE seq < 2 ORDER BY seq', 'events.sqlite3'),
                         [(far, '2026-10-15'), (1792022400000 + day, '2026-10-15')], "the event keeps its device's time")
        self.assertEqual(self.query('SELECT day FROM daily_events ORDER BY day'),
                         [('2025-09-10',), ('2026-10-15',), ('2026-10-16',), ('9999-12-31',)])

    def test_a_batch_id_reused_with_other_bytes_is_left(self):
        FakeR2.objects[okey(B1, day='2026-10-16')] = body(record(9))
        self.run_job('pull')
        reasons = {o['key']: o['reason'] for o in self.manifest()['left']}
        self.assertIn('other bytes', reasons[okey(B1, day='2026-10-16')])
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(3,)])

    def test_an_event_seen_twice_in_one_run_is_stored_once(self):
        FakeR2.objects[okey(B3)] = body(record(1, control='pencil', group='tools', layout='rail', input='touch'))
        self.run_job('pull')
        self.assertEqual(self.query("SELECT n FROM daily_events WHERE event = 'control.use'"), [(3,)])
        self.assertEqual(self.query('SELECT good, added FROM event_batches WHERE key = ?', args=(okey(B3),)), [(1, 0)])

    def test_bad_lines_are_not_stored_and_their_object_is_left(self):
        bad = dict(record(5), extra=1)
        lines = body(record(3, control='eraser', group='tools', layout='rail', input='pen')) + b'not json\n' + body(bad)
        lines += body(dict(record(6), app='noodlepads'), dict(record(7), seq=-1), dict(record(8), seq=True),
                      dict(record(9), tz=2000), dict(record(10), details=[]), dict(record(11), platform='android'))
        FakeR2.objects[okey(B3)] = lines
        FakeR2.objects[okey(B4)] = b'\xff\xfe not utf-8\n'
        FakeR2.objects['v1/stray.txt'] = b'not a batch'
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        m = self.manifest()
        reasons = {o['key']: o['reason'] for o in m['left']}
        self.assertIn('8 bad lines', reasons[okey(B3)])
        self.assertIn('line 2: not JSON', reasons[okey(B3)])
        self.assertIn('unknown columns extra', reasons[okey(B3)])
        self.assertIn('not UTF-8', reasons[okey(B4)])
        self.assertIn('not named', reasons['v1/stray.txt'])
        self.assertNotIn(okey(B3), [o['key'] for o in m['delete']])
        self.assertTrue(os.path.exists(os.path.join(self.out, 'raw', 'rejected', *okey(B3).split('/'))))
        self.assertEqual(self.query("SELECT details FROM events WHERE seq = 3", 'events.sqlite3'),
                         [('{"control":"eraser","group":"tools","input":"pen","layout":"rail"}',)],
                         'the good line of a rejected object is stored')
        self.run_job('ack')
        self.assertIn(okey(B3), FakeR2.objects, 'ack never deletes an object left')
        self.seed_next_run()
        FakeR2.calls = []
        self.run_job('pull')
        self.assertNotIn(('GET', okey(B3)), FakeR2.calls, 'not read again')
        self.assertIn(okey(B3), [o['key'] for o in self.manifest()['left']], 'and still left')

    def test_a_short_download_is_left(self):
        class Short(FakeR2):
            def listing(self, query):
                return super().listing(query).replace(b'<Size>', b'<Size>9')
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Short)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            code, out = self.run_job('pull', R2_ENDPOINT='http://127.0.0.1:%d' % server.server_address[1])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.manifest()['left']), 2)
        self.assertIn('the listing said', self.manifest()['left'][0]['reason'])
        self.assertEqual((self.kept(), self.query('SELECT COUNT(*) FROM event_batches')), ([], [(2,)]),
                         'recorded, so it takes no new object\'s place')
        self.seed_next_run()
        code, out = self.run_job('pull')
        self.assertEqual((code, self.manifest()['left'], len(self.manifest()['delete'])), (0, [], 2), out)
        self.assertEqual(self.query('SELECT DISTINCT status FROM event_batches'), [('stored',)], 'read again, and stored')
        self.assertEqual(self.query('SELECT COUNT(*) FROM events', 'events.sqlite3'), [(5,)])

    def test_events_and_keys_the_list_lacks_are_stored_and_named(self):
        FakeR2.objects[okey(B3)] = body(record(0, 'isopix.secret_tool', session='s-9'),
                                        record(1, session='s-9', control='x', colour='red'))
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertIn('not in the event list: control.use.colour (1)', out)
        self.assertIn('not in the event list: isopix.secret_tool (1)', out)
        self.assertEqual(self.manifest()['unlisted'], {'control.use.colour': 1, 'isopix.secret_tool': 1})
        self.assertEqual(self.query("SELECT key, n FROM daily_events WHERE event = 'isopix.secret_tool'"), [('{}', 1)])
        self.assertEqual(self.query("SELECT key FROM daily_events WHERE event = 'control.use' AND n = 1"),
                         [('{"control":"x","layout":null}',)], 'an absent summary key counts as null')

    def test_a_screen_view_without_to_is_counted_by_the_screen_it_was_sent_from(self):
        with open(self.events, 'w') as f:
            f.write(EVENTS_TOML.replace('details = ["from", "to"]\nsummary = []', 'details = ["from", "to"]\nsummary = ["to"]'))
        FakeR2.objects = {okey(B3): body(
            record(0, 'screen.view', **{'from': 'home'}),                     # Isopix, Orbit: on the new screen already
            record(1, 'screen.view', **{'from': 'home', 'to': 'settings'}),   # Noodle Pads: its own `to` stands
            dict(record(2, 'screen.view', **{'from': None}), screen=None),
            record(3, control='pencil'))}
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.query("SELECT key, n FROM daily_events WHERE event = 'screen.view' ORDER BY key"),
                         [('{"to":"canvas"}', 1), ('{"to":"settings"}', 1), ('{"to":null}', 1)])
        self.assertEqual(self.query('SELECT details FROM events WHERE seq IN (0, 3) ORDER BY seq', 'events.sqlite3'),
                         [('{"from":"home","to":"canvas"}',), ('{"control":"pencil"}',)], 'no other event gains a `to`')

    def test_a_record_with_no_player_counts_no_player(self):
        FakeR2.objects = {okey(B3): body(record(0, player=None, control='x'))}
        self.run_job('pull')
        self.assertEqual(self.query('SELECT COUNT(*) FROM day_players'), [(0,)])
        self.assertEqual(self.query('SELECT COUNT(*) FROM daily_events'), [(1,)])

    def test_ack_deletes_only_what_the_manifest_lists(self):
        self.run_job('pull')
        FakeR2.objects[okey(B3)] = body(record(0, session='late'))   # arrived after the pull
        FakeR2.objects['v1/stray.txt'] = b'x'
        del FakeR2.objects[okey(B2)]   # already gone: a 404 is fine
        code, out = self.run_job('ack')
        self.assertEqual(code, 0, out)
        self.assertIn('1 of 2 objects deleted, 1 already gone', out)
        self.assertEqual(sorted(FakeR2.objects), [okey(B3), 'v1/stray.txt'])

    def test_ack_refuses_a_manifest_naming_other_keys_or_another_bucket(self):
        os.makedirs(self.out)
        rejected = {'key': 'v1/anything', 'stored': 'rejected', 'arrived': '2026-09-18'}   # 30 days old: this one may go
        self.assertTrue(job.may_delete(rejected))
        for manifest in ({'bucket': BUCKET, 'delete': [{'key': 'v1/anything'}]},
                         {'bucket': BUCKET, 'delete': [dict(rejected, arrived='2026-09-19')]},
                         {'bucket': BUCKET, 'delete': [dict(rejected, arrived='')]},
                         {'bucket': BUCKET, 'delete': [dict(rejected, stored='earlier run')]},
                         {'bucket': BUCKET, 'delete': [dict(rejected, key='runs/anything')]},
                         {'bucket': 'other-events', 'delete': []},
                         {'bucket': BUCKET, 'delete': ['v1/2026-10-15/%s.jsonl' % B1]}):
            with open(os.path.join(self.out, 'manifest.json'), 'w') as f:
                json.dump(manifest, f)
            code, out = self.run_job('ack')
            self.assertEqual(code, 1, out)
        self.assertEqual(len(FakeR2.objects), 2)
        self.assertEqual(FakeR2.calls, [])

    def test_ack_with_no_manifest_fails(self):
        code, out = self.run_job('ack')
        self.assertEqual(code, 1, out)
        self.assertIn('manifest.json', out)

    def test_empty_bucket_is_a_pull(self):
        FakeR2.objects = {}
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.query('SELECT COUNT(*) FROM daily_events'), [(0,)])
        self.assertTrue(os.path.exists(os.path.join(self.out, 'events.sqlite3')))
        self.assertEqual(self.manifest()['delete'], [])

    def test_the_cap_stops_a_run(self):
        old = job.MAX_OBJECTS
        job.MAX_OBJECTS = 1
        try:
            env = self.env()
            with contextlib.redirect_stdout(io.StringIO()):
                code = job.main(['events_job.py', 'pull', '--app', 'isopix', '--bucket', BUCKET,
                                 '--events', self.events], env)
        finally:
            job.MAX_OBJECTS = old
        self.assertEqual(code, 0)
        self.assertEqual(len(self.manifest()['delete']), 1)

    def test_rejected_objects_never_take_a_new_ones_place(self):
        """A run once read the bucket's first 1000 names: that many rejected ones hid every later upload for 30 days."""
        bad = [okey(b) for b in (B1, B2, B3)]
        FakeR2.objects = {k: b'junk\n' for k in bad}
        with mock.patch.object(job, 'MAX_OBJECTS', 3):
            self.assertEqual(len(self.left_and_gone((10, 18))[0]), 3)
        new = okey(B4, '2026-10-19')
        FakeR2.objects[new] = body(record(0))
        FakeR2.calls = []
        with mock.patch.object(job, 'MAX_OBJECTS', 1):
            left, _, _ = self.left_and_gone((10, 19))
        self.assertEqual([k for _, k in FakeR2.calls if k != 'list'], [new], 'only the new one is read')
        self.assertEqual((sorted(left), [o['key'] for o in self.manifest()['delete']]), (bad, [new]))
        # Their last looks have an allowance of their own: a new object is read all the same, and none goes unread.
        later = okey(B4[:-1] + '9', '2026-11-14')
        FakeR2.objects[later] = body(record(1))
        FakeR2.calls = []
        with mock.patch.object(job, 'MAX_OBJECTS', 1):
            left, gone, _ = self.left_and_gone((11, 14))
        self.assertEqual([k for _, k in FakeR2.calls if k != 'list'], [later, bad[0]])
        self.assertEqual((sorted(left), list(gone)), (bad[1:], bad[:1]))

    def test_objects_that_download_short_never_take_a_new_ones_place(self):
        short = [okey(b) for b in (B1, B2)]
        new = okey(B3, '2026-10-19')

        class Short(FakeR2):
            def listing(self, query):
                xml = super().listing(query).decode()
                for k in short:
                    xml = xml.replace('<Key>%s</Key><Size>' % k, '<Key>%s</Key><Size>9' % k)
                return xml.encode()
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Short)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(self, 'endpoint', 'http://127.0.0.1:%d' % server.server_address[1]):
            self.assertEqual(sorted(self.left_and_gone((10, 18))[0]), short)
            FakeR2.objects[new] = body(record(9))
            FakeR2.calls = []
            with mock.patch.object(job, 'MAX_OBJECTS', 1):
                left, _, _ = self.left_and_gone((10, 19))
            self.assertEqual([k for _, k in FakeR2.calls if k != 'list'], [new, short[0]], 'the new one first')
            self.assertEqual(sorted(left), short)
            left, gone, _ = self.left_and_gone((11, 14))
        self.assertEqual((left, sorted(gone), self.kept()), ({}, short, short), 'copied, and gone after 30 days')

    def test_the_listing_is_bounded_and_says_so(self):
        for n in range(5):
            FakeR2.objects['v1/stray-%d' % n] = b'x'
        with mock.patch.object(job, 'MAX_PAGES', 2):
            code, out = self.run_job('pull')
        self.assertEqual((code, FakeR2.calls.count(('GET', 'list'))), (0, 2), out)
        self.assertIn('stopped listing at 4 names', out)

    def test_numbers_in_details_never_stop_a_run_or_a_later_step(self):
        """No column holds a details number: it stays JSON text, which JSON readers and SQL both take."""
        big = {'control': 2 ** 64, 'layout': -10 ** 4000, 'input': [2 ** 63, 1.5]}
        lines = body(record(0, **big)) + body(record(1, control='x')).replace(b'"x"', b'NaN')
        lines += body(record(2, control='x')).replace(b'"x"', b'1e999')
        lines += body(record(3, control='x')).replace(b'"x"', b'9' * 5000)
        FakeR2.objects = {okey(B3): lines}
        left, _, _ = self.left_and_gone((10, 18))
        self.assertIn('line 2: a number that cannot be stored; line 3: a number that cannot be stored', left[okey(B3)])
        (details,), = self.query('SELECT details FROM events WHERE seq = 0', 'events.sqlite3')
        self.assertEqual(json.loads(details), big)
        self.assertEqual(self.query("SELECT json_extract(details, '$.control') FROM events WHERE seq = 0", 'events.sqlite3'),
                         [(2.0 ** 64,)])
        self.assertEqual(self.query("SELECT json_extract(key, '$.control') FROM daily_events WHERE key LIKE '%18446744073709551616%'"),
                         [(2.0 ** 64,)], 'the stats page reads its keys this way')

    def test_unreachable_exits_75(self):
        s = socket.socket()
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
        s.close()
        code, out = self.run_job('pull', R2_ENDPOINT='http://127.0.0.1:%d' % port)
        self.assertEqual(code, 75, out)
        FakeR2.fail_with = 503
        self.assertEqual(self.run_job('pull')[0], 75)
        FakeR2.fail_with = 429
        self.assertEqual(self.run_job('pull')[0], 75)

    def test_a_refused_token_fails(self):
        code, out = self.run_job('pull', R2_SECRET_ACCESS_KEY='wrong')
        self.assertEqual(code, 1, out)
        self.assertIn('403', out)

    def test_missing_settings_fail(self):
        code, out = self.run_job('pull', R2_ACCESS_KEY_ID='')
        self.assertEqual((code, 'R2_ACCESS_KEY_ID' in out), (1, True), out)
        code, out = self.run_job('pull', R2_ENDPOINT='', R2_ACCOUNT_ID='')
        self.assertEqual((code, 'R2_ACCOUNT_ID' in out), (1, True), out)
        code, out = self.run_job('pull', TELEMETRY_OUT='')
        self.assertEqual((code, 'TELEMETRY_OUT' in out), (1, True), out)
        code, out = self.run_job('pull', '--events', os.path.join(self.dir, 'none.toml'))
        self.assertEqual((code, 'event list' in out), (1, True), out)

    def test_the_account_makes_the_endpoint(self):
        r2 = job.R2({'R2_ACCESS_KEY_ID': 'a', 'R2_SECRET_ACCESS_KEY': 'b', 'R2_ACCOUNT_ID': 'f' * 32}, BUCKET)
        self.assertEqual((r2.scheme, r2.host), ('https', 'f' * 32 + '.' + 'r2.cloudflarestorage.com'))

    def test_usage(self):
        for argv in ([], ['pull'], ['pull', '--bucket', BUCKET], ['ack'], ['ack', '--bucket', 'Bad_Name'], ['nope']):
            r = subprocess.run([sys.executable, JOB] + argv, env=self.env(), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(r.returncode, 2, (argv, r.stdout))


# A converter as an app writes one: uploads are lines of "session at word", and a session runs on across uploads.
CONVERTER = """
import hashlib, re
KEY = re.compile(r'^v1/(?P<day>\\d{4}-\\d{2}-\\d{2})/(?P<app>phone|watch)-(?P<batch>[0-9a-f]{32})[.]log$')
FIX = False

def check(name, data):
    if hashlib.md5(data).hexdigest() != KEY.match(name).group('batch') and not FIX:
        return 'the bytes do not match the name'

def convert(uploads, db):
    db.execute('CREATE TABLE IF NOT EXISTS sessions (session TEXT PRIMARY KEY, next INTEGER NOT NULL)')
    for u in sorted(uploads, key=lambda u: int(u.data.split()[1])):
        for line in u.data.decode().splitlines():
            session, at, word = line.split(' ')
            row = db.execute('SELECT next FROM sessions WHERE session = ?', (session,)).fetchone()
            seq = row[0] if row else 0
            db.execute('INSERT OR REPLACE INTO sessions VALUES (?, ?)', (session, seq + 1))
            yield u.key, {'app': 'orbit', 'platform': 'android', 'form': KEY.match(u.key).group('app'),
                          'version': '1', 'player': 'p-1', 'session': session, 'seq': seq, 'at': int(at), 'tz': None,
                          'event': 'app.open', 'screen': None,
                          'details': {'first_run': word, '_raw': u.modified}}

def carry(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'batches'").fetchone():
        yield from db.execute('SELECT key, batch, day, bytes, sha256, reason FROM batches')
"""
AT = 1792022400000   # 2026-10-15 00:00 UTC


def upload(text, app='watch', day='2026-10-15'):
    data = text.encode()
    return 'v1/%s/%s-%s.log' % (day, app, hashlib.md5(data).hexdigest()), data


class ConverterTest(JobBase):
    """--converter: an app's own upload format, through the same job."""

    def setUp(self):
        super().setUp()
        self.converter = os.path.join(self.dir, 'converter.py')
        self.write(CONVERTER)
        self.late, late = upload('s-1 %d c\n' % (AT + 2))   # the same session's second upload
        self.early, early = upload('s-1 0 a\ns-1 %d b\n' % (AT + 1), day='2026-10-16')
        FakeR2.objects = {self.late: late, self.early: early}

    def write(self, text):
        with open(self.converter, 'w') as f:
            f.write(text)

    def run_job(self, *args, **extra):
        args = list(args) + ['--converter', self.converter]
        if args[0] == 'pull':
            args += ['--app', 'orbit', '--events', self.events]
        args += ['--bucket', BUCKET]
        out = io.StringIO()
        with mock.patch.object(job, 'now', lambda: self.now), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = job.main([JOB] + args, self.env(**extra))
        return code, out.getvalue()

    def words(self):
        return [(seq, json.loads(d)['first_run'], received) for seq, d, received in self.query(
            'SELECT seq, details, received FROM events ORDER BY session, seq', 'events.sqlite3')]

    def total(self):
        return self.query('SELECT COALESCE(SUM(n), 0) FROM daily_events')[0][0]

    def test_a_session_across_uploads_is_converted_in_one_call_and_in_time_order(self):
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.words(), [(0, 'a', '2026-10-16'), (1, 'b', '2026-10-16'), (2, 'c', '2026-10-15')])
        self.assertEqual(self.query('SELECT at, tz FROM events WHERE seq = 0', 'events.sqlite3'), [(0, None)])
        self.assertEqual(self.query('SELECT key, lines, good, added, bad, status FROM event_batches ORDER BY key'),
                         [(self.late, 1, 1, 1, 0, 'stored'), (self.early, 2, 2, 2, 0, 'stored')])
        self.assertEqual(self.query('SELECT day, players FROM daily_players ORDER BY day'),
                         [('1970-01-01', 1), ('2026-10-15', 1)])
        self.assertNotIn('_raw', out, 'a key of the converter\'s own is not an unlisted one')
        self.assertIn('2026-10-15T06:30', self.query('SELECT details FROM events', 'events.sqlite3')[0][0])
        self.assertTrue(os.path.exists(os.path.join(self.out, 'raw', *self.late.split('/'))))
        self.assertEqual(self.run_job('ack')[0], 0)
        self.assertEqual(FakeR2.objects, {})

        self.seed_next_run()   # the session goes on in a later run
        more, data = upload('s-1 %d d\n' % (AT + 3))
        FakeR2.objects = {more: data}
        self.run_job('pull')
        self.assertEqual((self.words(), self.total()), ([(3, 'd', '2026-10-15')], 4))

    def test_a_repull_and_a_copy_convert_nothing_twice(self):
        copy = self.late.replace('2026-10-15', '2026-10-17')
        FakeR2.objects[copy] = FakeR2.objects[self.late]
        self.run_job('pull')
        self.assertEqual(self.total(), 3)
        self.seed_next_run()
        code, out = self.run_job('pull')
        self.assertEqual((code, self.total(), self.words()), (0, 3, []), out)
        self.assertEqual(len(self.manifest()['delete']), 3)

    def test_an_upload_the_converter_refuses_waits_30_days_and_never_holds_its_batch_id(self):
        good = FakeR2.objects[self.late]
        FakeR2.objects[self.late] = b's-1 1 x\n'   # damaged on the way
        retry = self.late.replace('2026-10-15', '2026-10-17')
        self.run_job('pull')
        self.assertEqual((self.total(), [o['key'] for o in self.manifest()['left']]), (2, [self.late]))
        rejected = os.path.join('raw', 'rejected', *self.late.split('/'))
        self.assertTrue(os.path.exists(os.path.join(self.out, rejected)))
        self.run_job('ack')
        self.assertEqual(list(FakeR2.objects), [self.late])

        self.seed_next_run()
        FakeR2.objects[retry] = good   # the device sends it again whole
        self.run_job('pull')
        self.assertEqual(self.words(), [(2, 'c', '2026-10-17')])
        self.assertFalse(os.path.exists(os.path.join(self.out, rejected)), 'the same bytes are copied once')
        self.run_job('ack')

        self.now = datetime.datetime(2026, 11, 14, 9, 0, tzinfo=UTC)
        code, out = self.run_job('pull')
        self.assertIn('rejected and past 30 days', out)
        self.run_job('ack')
        self.assertEqual((FakeR2.objects, self.total()), ({}, 3))

    def test_a_corrected_converter_takes_an_upload_it_refused(self):
        wrong = 'v1/2026-10-15/watch-%s.log' % ('0' * 32)
        FakeR2.objects = {wrong: b's-9 5 x\n'}
        self.run_job('pull')
        self.assertEqual(self.total(), 0)
        self.write(CONVERTER.replace('FIX = False', 'FIX = True'))
        self.run_job('pull')
        self.assertEqual((self.total(), self.manifest()['left']), (1, []))

    def test_a_bad_event_rejects_its_upload_and_the_good_ones_are_counted_once(self):
        k, data = upload('s-2 5 a\ns-2 %d b\ns-2 7 c\n' % job.MAX_AT)
        FakeR2.objects = {k: data}
        for _ in range(2):
            code, out = self.run_job('pull')
            self.assertEqual(code, 0, out)
            self.assertIn('1 bad event (event 2: bad at)', self.manifest()['left'][0]['reason'])
            self.assertEqual(self.total(), 2)

    def test_uploads_the_apps_own_job_stored_are_carried_and_not_counted_again(self):
        os.makedirs(self.out)
        gone, _ = upload('s-0 1 z\n')
        bad = 'v1/2026-10-15/watch-%s.log' % ('0' * 32)
        FakeR2.objects[bad] = b'junk'
        c = sqlite3.connect(os.path.join(self.out, 'data.sqlite3'))
        with c:
            c.execute('CREATE TABLE batches (key TEXT PRIMARY KEY, batch, day, bytes, sha256, reason)')
            for k, day, data, why in ((self.late, '2026-10-15', FakeR2.objects[self.late], None),
                                      (gone, '2026-10-15', b's-0 1 z\n', None), (bad, '2026-10-15', b'junk', 'junk')):
                c.execute('INSERT INTO batches VALUES (?, ?, ?, ?, ?, ?)',
                          (k, k[-36:-4], day, len(data), hashlib.sha256(data).hexdigest(), why))
        c.close()
        copy = self.late.replace('2026-10-15', '2026-10-17')   # one still in the bucket, and one sent again
        FakeR2.objects[copy] = FakeR2.objects[self.late]
        for _ in range(2):
            code, out = self.run_job('pull')
            self.assertEqual((code, self.total()), (0, 2), out)
        self.assertEqual(self.query('SELECT COUNT(*) FROM event_batches'), [(5,)])
        self.assertFalse(os.path.exists(os.path.join(self.out, 'raw', 'rejected')), 'its copy was kept already')
        self.assertEqual(self.run_job('ack')[0], 0)
        self.assertEqual(list(FakeR2.objects), [bad])

    def test_a_converters_reason_no_database_takes_never_stops_the_run(self):
        self.write(CONVERTER.replace("return 'the bytes do not match the name'", "return 'x' * 500 + chr(0xd83d)"))
        FakeR2.objects = {'v1/2026-10-15/watch-%s.log' % ('0' * 32): b'junk'}
        code, out = self.run_job('pull')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.manifest()['left'][0]['reason'], 'x' * job.MAX_TEXT + '…')

    def test_an_endless_summary_value_is_cut_in_the_count_and_whole_in_the_event(self):
        k, data = upload('s-3 5 %s\n' % ('w' * 5000))
        FakeR2.objects = {k: data}
        self.run_job('pull')
        self.assertEqual(self.query('SELECT key FROM daily_events'), [('{"first_run":"%s"}' % ('w' * job.MAX_TEXT),)])
        self.assertEqual(self.words(), [(0, 'w' * 5000, '2026-10-15')])

    def test_ack_without_the_converter_deletes_nothing(self):
        self.run_job('pull')
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = job.main([JOB, 'ack', '--bucket', BUCKET], self.env())
        self.assertEqual((code, len(FakeR2.objects)), (1, 2), out.getvalue())

    def test_a_converter_missing_a_part_fails(self):
        for text, why in (('import re\nKEY = re.compile("x")', 'groups day and batch'),
                          (CONVERTER.replace('def convert', 'def other'), 'has no convert()')):
            self.write(text)
            code, out = self.run_job('pull')
            self.assertEqual(code, 1)
            self.assertIn(why, out)
        os.remove(self.converter)
        self.assertIn('no converter at', self.run_job('pull')[1])


class FormatTest(unittest.TestCase):
    def test_aws_published_get_object_example(self):
        # "Example: GET Object" from AWS's Signature Version 4 header-auth docs.
        when = datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc)
        headers = job.sigv4('GET', 'examplebucket.s3.amazonaws.com', '/test.txt', {'Range': 'bytes=0-9'}, b'',
                            'AKIAIOSFODNN7EXAMPLE', 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', 'us-east-1', when)
        self.assertTrue(headers['authorization'].endswith(
            'Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41'))

    def test_aws_published_list_objects_example(self):
        when = datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc)
        headers = job.sigv4('GET', 'examplebucket.s3.amazonaws.com', '/', {}, b'',
                            'AKIAIOSFODNN7EXAMPLE', 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', 'us-east-1', when,
                            {'max-keys': '2', 'prefix': 'J'})
        self.assertTrue(headers['authorization'].endswith(
            'Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7'))

    def test_the_check(self):
        self.assertIsNone(job.check(record(0), 'isopix', 'web'))
        self.assertIsNone(job.check(dict(record(0), player=None, screen=None), 'isopix', None))
        self.assertEqual(job.check([], 'isopix'), 'not a JSON object')
        r = record(0)
        del r['tz']
        self.assertEqual(job.check(r, 'isopix'), 'no tz')
        self.assertEqual(job.check(dict(record(0), at=0, form='car', session=''), 'isopix'), 'bad form, session, at')
        self.assertEqual(job.check(dict(record(0), version='v' * 201), 'isopix'), 'bad version')
        unsaid = dict(record(0), at=0, tz=None)
        self.assertEqual(job.check(unsaid, 'isopix'), 'bad at, tz')
        self.assertIsNone(job.check(unsaid, 'isopix', converted=True))

    def test_the_check_takes_a_ci_report(self):
        sys.path.insert(0, os.path.join(ROOT, 'tools'))
        import ci_report
        env = {'GITHUB_REPOSITORY': 'o/app', 'GITHUB_RUN_ID': '7', 'GITHUB_WORKFLOW': 'test', 'JOB_STATUS': 'success'}
        rec = json.loads(json.dumps(ci_report.record(env, None, 1792022400000)))
        self.assertIsNone(job.check(rec, 'ci', 'ci'))
        self.assertEqual(job.check(dict(rec, form='phone'), 'ci', 'ci'), None)   # forms are not tied to a platform
        self.assertEqual(job.check(rec, 'ci', 'web'), 'bad platform')

    def test_the_web_worker_and_the_job_agree_on_object_names(self):
        with open(os.path.join(ROOT, 'events', 'events-worker.js')) as f:
            src = f.read()
        self.assertIn('return `v1/${now.toISOString().slice(0, 10)}/${batch}.jsonl`;', src)
        self.assertTrue(job.KEY.match('v1/2026-10-15/%s.jsonl' % B1))


class TomlTest(unittest.TestCase):
    def test_reads_the_event_lists_shapes(self):
        doc = job.read_toml(EVENTS_TOML)
        self.assertEqual(doc['apps']['isopix']['forms'], ['phone', 'tablet', 'desktop'])
        self.assertEqual(doc['events']['app.open']['why'], 'How often each app "starts"')
        self.assertEqual(doc['events']['control.use']['details'], ['control', 'group', 'layout', 'input'])
        self.assertEqual(doc['events']['control.use']['skip'], {'orbit': 'no toolbar', 'other': 'x'})
        self.assertEqual(doc['events']['screen.view']['summary'], [])
        self.assertEqual(job.read_toml('a = 3\nb = true\nc = false\nd = -2\ne = {}\nf = "\\u00e9\\t"\n'),
                         {'a': 3, 'b': True, 'c': False, 'd': -2, 'e': {}, 'f': '\u00e9\t'})

    def test_agrees_with_tomllib(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest('tomllib is Python 3.11+')
        self.assertEqual(job.read_toml(EVENTS_TOML), tomllib.loads(EVENTS_TOML))
        real = os.path.join(os.path.dirname(ROOT), 'telemetry', 'events.toml')
        if os.path.exists(real):   # the telemetry repo checked out beside this one
            with open(real, encoding='utf-8') as f:
                text = f.read()
            self.assertEqual(job.read_toml(text), tomllib.loads(text))

    def test_refuses_what_it_does_not_read(self):
        for text in ('[[a]]\n', 'a = 1.5\n', 'a = "x\n', 'a = 1 b = 2\n', 'a = 1\na = 2\n', 'a = [1 2]\n',
                     'a = { b = 1 c = 2 }\n', 'a = "\\q"\n', 'a 1\n', '[a\n', '= 1\n', 'a = 1\n[a]\n',
                     'a = 1\n[a.b]\n', 'a = { b = 1 }\nb = 2\n[a.b.c]\n', 'a = { b }\n', 'a = { a.b = 1, a = 2 }\n'):
            with self.assertRaises(ValueError, msg=text):
                job.read_toml(text)

    def test_load_events_falls_back_without_tomllib(self):
        d = tempfile.mkdtemp(prefix='events-toml.')
        try:
            path = os.path.join(d, 'events.toml')
            with open(path, 'w') as f:
                f.write(EVENTS_TOML)
            real_import = __builtins__['__import__'] if isinstance(__builtins__, dict) else __builtins__.__import__

            def no_tomllib(name, *args, **kwargs):
                if name == 'tomllib':
                    raise ImportError(name)
                return real_import(name, *args, **kwargs)
            import builtins
            builtins.__import__ = no_tomllib
            try:
                events, apps = job.load_events(path)
            finally:
                builtins.__import__ = real_import
            self.assertEqual(events['control.use'], ({'control', 'group', 'layout', 'input'}, ['control', 'layout']))
            self.assertEqual(apps['orbit']['platform'], 'android')
            with open(path, 'w') as f:
                f.write('[events."x"]\nsummary = 1.5\n')
            with self.assertRaises(job.Fail):
                job.load_events(path)
            with open(path, 'w') as f:
                f.write('[events]\nx = 1\n')
            with self.assertRaises(job.Fail):
                job.load_events(path)
        finally:
            shutil.rmtree(d)


if __name__ == '__main__':
    unittest.main()
