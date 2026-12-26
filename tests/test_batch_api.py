"""Tests for atomic POST /v1/lists/batch and operation retention.

Stdlib only; sets a dummy MINER_API_KEY before importing miner/server.
"""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

# Must happen before importing miner (KEY is validated at import).
os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.infrastructure.storage import Storage
from app.interfaces.http import server as http_server
from app.services import miner


CONFIG_ALPHA_BETA_GAMMA = (
    b"import twitch_miner\n"
    b"from twitch_miner import Streamer\n"
    b"twitch_miner.mine([Streamer('alpha'), Streamer('beta'), Streamer('gamma')])\n"
)


def seed_db(path, logins=('alpha', 'beta', 'gamma')):
    st = Storage(path)
    with st.db() as c:
        for i, login in enumerate(logins):
            c.execute(
                "INSERT INTO channels(id,login,balance,alerts) VALUES(?,?,500,1)",
                (str(i + 1), login),
            )
    return st


_NO_BODY = object()


class FakeHttpHandler:
    """Handler stand-in with real JSON body parsing from rfile/Content-Length."""

    body = http_server.Handler.body
    handle_request = http_server.Handler.handle_request

    def __init__(self, method, path, payload=_NO_BODY, headers=None):
        self.command = method
        self.path = path
        self.headers = dict(headers or {})
        data = b''
        if payload is not _NO_BODY:
            data = json.dumps(payload).encode()
            self.headers['Content-Length'] = str(len(data))
        self.rfile = io.BytesIO(data)
        self.responded = []

    def respond(self, status, obj):
        self.responded.append((status, obj))


def request(method, path, payload=_NO_BODY, headers=None):
    return http_server.Handler.handle_request(
        FakeHttpHandler(method, path, payload, headers)
    )


class FakeBatchHandler:
    """Minimal handler stand-in for direct Handler.handle_request calls."""

    def __init__(self, headers=None, payload=None):
        self.headers = headers or {}
        self.command = 'POST'
        self.path = '/v1/lists/batch'
        self.payload = payload
        self.body_limits = []

    def body(self, max_size=16384):
        self.body_limits.append(max_size)
        return self.payload

    def respond(self, status, obj):
        raise AssertionError('handle_request should return status/data')


class BatchApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.config_path = os.path.join(self.tmp.name, 'run.py')
        with open(self.config_path, 'wb') as f:
            f.write(CONFIG_ALPHA_BETA_GAMMA)
        self.storage = seed_db(self.db)
        self.patch = mock.patch.multiple(
            miner, DB=self.db, CONFIG=self.config_path
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def read_config(self):
        with open(self.config_path, 'rb') as f:
            return f.read()

    def config_inode(self):
        return os.stat(self.config_path).st_ino

    def query(self, sql, args=()):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            return c.execute(sql, args).fetchall()


class GenericBatchApiTests(BatchApiTestCase):
    def test_batch_item_errors_do_not_cancel_siblings(self):
        from app.services import profiles
        with mock.patch.object(profiles, 'active_id', return_value=None):
            status, data = request('POST', '/v1/batch', {'requests': [
                {'id': 'a', 'method': 'GET', 'path': '/v1/online'},
                {'id': 'b', 'method': 'DELETE', 'path': '/v1/channels/missing'},
                {'id': 'c', 'method': 'GET', 'path': '/v1/lists'},
            ]})
        self.assertEqual(status, 200)
        self.assertEqual([r['id'] for r in data['results']], ['a', 'b', 'c'])
        self.assertEqual(
            [r['status'] for r in data['results']], [200, 404, 200]
        )
        self.assertIn('error', data['results'][1]['body'])
        self.assertEqual(data['results'][2]['status'], 200)

    def test_batch_preserves_202_and_order(self):
        status, data = request('POST', '/v1/batch', {'requests': [
            {'id': 'refresh', 'method': 'POST', 'path': '/v1/refresh'},
            {'id': 'settings', 'method': 'GET', 'path': '/v1/settings'},
        ]})
        self.assertEqual(status, 200)
        self.assertEqual(
            [r['id'] for r in data['results']], ['refresh', 'settings']
        )
        self.assertEqual([r['status'] for r in data['results']], [202, 200])
        self.assertEqual(data['results'][0]['body']['status'], 'requested')
        self.assertIn('interval', data['results'][1]['body'])

    def test_batch_per_item_profile_checks_match_direct_calls(self):
        from app.services import profiles
        with mock.patch.object(profiles, 'active_id', return_value=2):
            status, data = request(
                'POST', '/v1/batch',
                {'requests': [
                    {'id': 'online', 'method': 'GET', 'path': '/v1/online'},
                    {'id': 'list', 'method': 'PUT', 'path': '/v1/lists/alpha',
                     'body': {'list': 'white'}},
                    {'id': 'notify', 'method': 'GET',
                     'path': '/v1/channels/alpha/notifications'},
                ]},
                headers={'X-Profile-Id': '1'},
            )
        self.assertEqual(status, 200)
        self.assertEqual([r['status'] for r in data['results']], [200, 409, 409])
        for item in data['results'][1:]:
            self.assertEqual(
                item['body'], {'error': cfg.PROFILE_MISMATCH_MSG}
            )

    def test_batch_rejects_invalid_shapes_before_any_item(self):
        refresh = {'id': 'ok', 'method': 'POST', 'path': '/v1/refresh'}
        nested = [
            {'id': 'x', 'method': 'POST', 'path': '/v1/batch'},
            {'id': 'x', 'method': 'POST', 'path': '/v1/lists/batch'},
            {'id': 'x', 'method': 'GET', 'path': '/v1/%62atch'},
            {'id': 'x', 'method': 'GET', 'path': '/v1/lists/batch/'},
        ]
        cases = [
            {},
            {'requests': 'nope'},
            {'requests': []},
            {'requests': [dict(refresh, id=f'r{i}') for i in range(51)]},
            {'requests': [refresh, dict(refresh)]},
            {'requests': [refresh, {'id': 'x', 'method': 'OPTIONS', 'path': '/v1/online'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'get', 'path': '/v1/online'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'GET', 'path': 'v1/online'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'GET', 'path': 'http://localhost/v1/online'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'GET', 'path': '//localhost/v1/online'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'GET', 'path': '/v1/online#frag'}]},
            {'requests': [refresh, {'id': '', 'method': 'GET', 'path': '/v1/online'}]},
            {'requests': [refresh, {'id': 'x' * 129, 'method': 'GET', 'path': '/v1/online'}]},
            {'requests': [refresh, {'id': 1, 'method': 'GET', 'path': '/v1/online'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'GET'}]},
            {'requests': [refresh, {'id': 'x', 'method': 'GET', 'path': '/v1/online', 'extra': 1}]},
            {'requests': [refresh, 'nope']},
            {'requests': [refresh, {'id': 'x', 'method': 'POST', 'path': '/v1/refresh', 'body': []}]},
            {'requests': [refresh, {'id': 'x', 'method': 'POST', 'path': '/v1/refresh', 'body': None}]},
            {'requests': [refresh], 'extra': 1},
        ] + [{'requests': [refresh, item]} for item in nested]
        with mock.patch.object(
            miner, 'refresh',
            side_effect=AssertionError('batch must validate before running items'),
        ) as refresh_spy:
            for payload in cases:
                with self.subTest(payload=str(payload)[:100]):
                    with self.assertRaises(miner.Problem) as ctx:
                        request('POST', '/v1/batch', payload)
                    self.assertEqual(ctx.exception.status, 400)
            refresh_spy.assert_not_called()
        self.assertEqual(
            self.query("SELECT value FROM settings WHERE key='refresh_request'"), []
        )
        with self.assertRaises(miner.Problem) as ctx:
            request('POST', '/v1/batch', [1, 2])
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(miner.Problem) as ctx:
            request('POST', '/v1/batch')
        self.assertEqual(ctx.exception.status, 400)

    def test_batch_runs_under_outer_lock_and_recover_once(self):
        from app.services import profiles
        events = []

        @contextlib.contextmanager
        def fake_lock():
            events.append('lock')
            yield
            events.append('unlock')

        def record(name, value):
            def call(*args, **kwargs):
                events.append(name)
                return value
            return call

        fake = FakeHttpHandler(
            'POST', '/v1/batch',
            {'requests': [
                {'id': 'online', 'method': 'GET', 'path': '/v1/online'},
                {'id': 'settings', 'method': 'GET', 'path': '/v1/settings'},
                {'id': 'diagnostics', 'method': 'GET', 'path': '/v1/diagnostics'},
            ]},
            headers={'X-API-Key': 'x' * 32},
        )
        with mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(
                    profiles, 'recover',
                    side_effect=lambda: events.append('recover'),
                ), \
                mock.patch.object(miner, 'online_status', side_effect=record(
                    'online', {'channels': [], 'source_ready': False}
                )), \
                mock.patch.object(miner, 'settings', side_effect=record(
                    'settings', {'interval': 2}
                )), \
                mock.patch.object(miner, 'diagnostics', side_effect=record(
                    'diagnostics', {'source_status': 'waiting'}
                )):
            http_server.Handler.dispatch(fake)
        self.assertEqual(fake.responded, [(200, {'results': [
            {'id': 'online', 'status': 200,
             'body': {'channels': [], 'source_ready': False}},
            {'id': 'settings', 'status': 200, 'body': {'interval': 2}},
            {'id': 'diagnostics', 'status': 200,
             'body': {'source_status': 'waiting'}},
        ]})])
        self.assertEqual(
            events, ['lock', 'recover', 'online', 'settings', 'diagnostics', 'unlock']
        )

    def test_batch_unknown_route_is_404_and_siblings_continue(self):
        with mock.patch.object(
            miner, 'online_status',
            return_value={'channels': [], 'source_ready': False},
        ):
            status, data = request('POST', '/v1/batch', {'requests': [
                {'id': 'missing', 'method': 'GET', 'path': '/v1/missing'},
                {'id': 'ok', 'method': 'GET', 'path': '/v1/online'},
            ]})
        self.assertEqual(status, 200)
        self.assertEqual(data['results'], [
            {'id': 'missing', 'status': 404,
             'body': {'error': cfg.ERR_ENDPOINT_NOT_FOUND}},
            {'id': 'ok', 'status': 200,
             'body': {'channels': [], 'source_ready': False}},
        ])

    def test_batch_item_profile_check_precedes_body_validation(self):
        from app.services import profiles
        with mock.patch.object(profiles, 'active_id', return_value=1):
            status, data = request(
                'POST', '/v1/batch',
                {'requests': [
                    {'id': 'profile', 'method': 'POST',
                     'path': '/v1/profiles'},
                ]},
                headers={'X-Profile-Id': '2'},
            )
        self.assertEqual(status, 200)
        self.assertEqual(data['results'], [{
            'id': 'profile', 'status': 409,
            'body': {'error': cfg.PROFILE_MISMATCH_MSG},
        }])

    def test_oversized_list_body_is_400_direct_and_in_outer_batch(self):
        oversized = {
            'white': [], 'black': [],
            'pad': 'x' * (cfg.API_BATCH_BODY_LIMIT + 1),
        }
        with mock.patch.object(
            miner, 'lists_import',
            side_effect=AssertionError('route logic must not run'),
        ):
            with self.assertRaises(miner.Problem) as ctx:
                request('POST', '/v1/lists/import', oversized)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.msg, cfg.ERR_JSON_BODY)
        outer = {'requests': [{
            'id': 'imp', 'method': 'POST', 'path': '/v1/lists/import',
            'body': oversized,
        }]}
        with mock.patch.object(
            miner, 'lists_import',
            side_effect=AssertionError('route logic must not run'),
        ):
            with self.assertRaises(miner.Problem) as ctx:
                request('POST', '/v1/batch', outer)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.msg, cfg.ERR_JSON_BODY)

    def test_batch_item_1m_limit_error_is_isolated(self):
        from app.interfaces.http import routes
        from app.services import profiles
        oversized = {
            'white': [], 'black': [],
            'pad': 'x' * (cfg.API_BATCH_BODY_LIMIT + 1),
        }
        outer = {'requests': [
            {'id': 'too-big', 'method': 'POST', 'path': '/v1/lists/import',
             'body': oversized},
            {'id': 'ok', 'method': 'GET', 'path': '/v1/online'},
        ]}
        fake = FakeHttpHandler('POST', '/v1/batch')
        with mock.patch.object(
                profiles, 'active_id', return_value=None
        ), mock.patch.object(
                miner, 'lists_import',
                side_effect=AssertionError('route logic must not run'),
        ) as imp, mock.patch.object(
                miner, 'online_status',
                return_value={'channels': [], 'source_ready': False},
        ):
            status, data = routes.handle_route(
                fake, 'POST', '/v1/batch',
                lambda max_size=cfg.API_BATCH_BODY_LIMIT: outer,
            )
        self.assertEqual(status, 200)
        self.assertEqual(data['results'], [
            {'id': 'too-big', 'status': 400,
             'body': {'error': cfg.ERR_JSON_BODY}},
            {'id': 'ok', 'status': 200,
             'body': {'channels': [], 'source_ready': False}},
        ])
        imp.assert_not_called()

    def test_batch_unexpected_item_exception_isolated(self):
        stderr = io.StringIO()
        with mock.patch.object(
            miner, 'settings', side_effect=RuntimeError('boom')
        ), contextlib.redirect_stderr(stderr):
            status, data = request('POST', '/v1/batch', {'requests': [
                {'id': 'settings', 'method': 'GET', 'path': '/v1/settings'},
                {'id': 'online', 'method': 'GET', 'path': '/v1/online'},
            ]})
        self.assertEqual(status, 200)
        self.assertEqual([r['id'] for r in data['results']], ['settings', 'online'])
        self.assertEqual(data['results'][0]['status'], 500)
        self.assertEqual(data['results'][0]['body'], {
            'error': cfg.ERR_INTERNAL.format(error_type='RuntimeError'),
        })
        self.assertEqual(data['results'][1]['status'], 200)
        self.assertIn('RuntimeError', stderr.getvalue())


class ListsBatchTests(BatchApiTestCase):
    def test_lists_batch_applies_in_order_and_rewrites_run_py_once(self):
        inode = self.config_inode()
        before = time.time()
        with mock.patch.object(
            miner, 'write_inplace', wraps=miner.write_inplace
        ) as write_spy:
            result = miner.lists_batch({'operations': [
                {'login': 'Alpha', 'list': 'black', 'operation_id': 'op-1'},
                {'login': 'beta', 'list': 'white', 'operation_id': 'op-2'},
                {'login': 'gamma', 'list': None, 'operation_id': 'op-3'},
            ]})
        after = time.time()
        self.assertEqual(result, {'ok': True, 'results': [
            {'operation_id': 'op-1', 'login': 'alpha', 'list': 'black', 'applied': True},
            {'operation_id': 'op-2', 'login': 'beta', 'list': 'white', 'applied': True},
            {'operation_id': 'op-3', 'login': 'gamma', 'list': None, 'applied': True},
        ]})
        self.assertEqual(write_spy.call_count, 1)
        config = self.read_config()
        self.assertNotIn(b"Streamer('alpha')", config)
        self.assertIn(b"Streamer('beta')", config)
        self.assertIn(b"Streamer('gamma')", config)
        self.assertEqual(self.config_inode(), inode)
        rows = self.query(
            "SELECT id,login,list,created_at FROM watchlist_operations ORDER BY id"
        )
        self.assertEqual([r[:3] for r in rows], [
            ('op-1', 'alpha', 'black'),
            ('op-2', 'beta', 'white'),
            ('op-3', 'gamma', 'none'),
        ])
        for _, _, _, created_at in rows:
            self.assertIsInstance(created_at, int)
            self.assertGreaterEqual(created_at, int(before))
            self.assertLessEqual(created_at, int(after))
        self.assertEqual(miner.lists_get(), {'white': ['beta'], 'black': ['alpha']})
        self.assertEqual(
            self.query("SELECT count(*) FROM channels WHERE login='alpha'")[0][0], 0
        )

    def test_lists_batch_reuses_and_mismatches_are_atomic(self):
        first = miner.lists_batch({'operations': [
            {'login': 'alpha', 'list': 'white', 'operation_id': 'op-1'},
        ]})
        self.assertTrue(first['results'][0]['applied'])
        initial = self.read_config()
        inode = self.config_inode()
        with self.assertRaises(miner.Problem) as ctx:
            miner.lists_batch({'operations': [
                {'login': 'beta', 'list': 'black', 'operation_id': 'op-2'},
                {'login': 'alpha', 'list': 'black', 'operation_id': 'op-1'},
            ]})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(miner.lists_get(), {'white': ['alpha'], 'black': []})
        self.assertEqual(self.read_config(), initial)
        self.assertEqual(self.config_inode(), inode)
        self.assertEqual(
            self.query("SELECT count(*) FROM watchlist_operations WHERE id='op-2'")[0][0],
            0,
        )
        self.assertEqual(
            self.query("SELECT count(*) FROM channels WHERE login='beta'")[0][0], 1
        )
        # Replaying op-1 with the same target is a no-op with no file rewrite.
        with mock.patch.object(
            miner, 'write_inplace', side_effect=AssertionError('run.py must not be rewritten')
        ):
            replay = miner.lists_batch({'operations': [
                {'login': 'alpha', 'list': 'white', 'operation_id': 'op-1'},
            ]})
        self.assertEqual(replay, {'ok': True, 'results': [
            {'operation_id': 'op-1', 'login': 'alpha', 'list': 'white', 'applied': False},
        ]})
        self.assertEqual(self.read_config(), initial)
        self.assertEqual(
            self.query("SELECT id,login,list FROM watchlist_operations WHERE id='op-1'"),
            [('op-1', 'alpha', 'white')],
        )

    def test_lists_batch_validates_all_shapes_before_effects(self):
        initial_config = self.read_config()
        inode = self.config_inode()
        cases = [
            {},
            {'operations': []},
            {'operations': [
                {'login': f'u{i}', 'list': 'white', 'operation_id': f'op-{i}'}
                for i in range(501)
            ]},
            {'operations': [
                {'login': 'Alpha', 'list': 'white', 'operation_id': 'op-1'},
                {'login': 'alpha', 'list': 'black', 'operation_id': 'op-2'},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'white', 'operation_id': 'op-1'},
                {'login': 'beta', 'list': 'white', 'operation_id': 'op-1'},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'white', 'operation_id': 'bad id'},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'white', 'operation_id': 'x' * 129},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'white', 'operation_id': 'op-1', 'extra': 1},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'white'},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'grey', 'operation_id': 'op-1'},
            ]},
            {'operations': [
                {'login': 'bad login', 'list': 'white', 'operation_id': 'op-1'},
            ]},
            {'operations': [
                {'login': 'alpha', 'list': 'white', 'operation_id': 'op-1'},
            ], 'extra': 1},
            {'operations': 'nope'},
        ]
        for payload in cases:
            with self.subTest(payload=str(payload)[:80]):
                with self.assertRaises(miner.Problem) as ctx:
                    miner.lists_batch(payload)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(self.read_config(), initial_config)
                self.assertEqual(self.config_inode(), inode)
                self.assertEqual(
                    self.query("SELECT count(*) FROM watchlist_operations")[0][0], 0
                )
                tables = {
                    r[0] for r in self.query(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if 'watchlist_names' in tables:
                    self.assertEqual(
                        self.query("SELECT count(*) FROM watchlist_names")[0][0], 0
                    )

    def test_lists_batch_restores_run_py_on_db_failure(self):
        miner.lists_get()  # Materialize empty baseline list tables.
        initial = self.read_config()
        inode = self.config_inode()
        original_purge = Storage.purge_channel
        calls = {'n': 0}

        def failing_purge(c, login):
            calls['n'] += 1
            if calls['n'] == 2:
                raise sqlite3.OperationalError('simulated failure')
            return original_purge(c, login)

        with mock.patch.object(
            Storage, 'purge_channel', side_effect=failing_purge
        ):
            with self.assertRaises(miner.Problem) as ctx:
                miner.lists_batch({'operations': [
                    {'login': 'alpha', 'list': 'black', 'operation_id': 'op-1'},
                    {'login': 'beta', 'list': 'black', 'operation_id': 'op-2'},
                ]})
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(self.read_config(), initial)
        self.assertEqual(self.config_inode(), inode)
        self.assertEqual(calls['n'], 2)
        self.assertEqual(self.query("SELECT login,list FROM watchlist_names"), [])
        self.assertEqual(self.query("SELECT count(*) FROM watchlist_operations")[0][0], 0)

    def test_lists_batch_retention_prunes_old_except_incoming_ids(self):
        miner.lists_get()  # Materialize baseline list tables.
        old = int(time.time() - 31 * 86400)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute(
                "INSERT INTO watchlist_operations(id,login,list,created_at) VALUES(?,?,?,?)",
                ('old-1', 'alpha', 'white', old),
            )
            c.execute(
                "INSERT INTO watchlist_operations(id,login,list,created_at) VALUES(?,?,?,?)",
                ('old-2', 'beta', 'white', old),
            )
            c.execute(
                "INSERT INTO watchlist_operations(id,login,list,created_at) VALUES(?,?,?,?)",
                ('legacy', 'gamma', 'black', None),
            )
            c.commit()
        before = time.time()
        result = miner.lists_batch({'operations': [
            {'login': 'beta', 'list': 'white', 'operation_id': 'old-2'},
            {'login': 'alpha', 'list': 'white', 'operation_id': 'new-1'},
        ]})
        after = time.time()
        self.assertEqual(result, {'ok': True, 'results': [
            {'operation_id': 'old-2', 'login': 'beta', 'list': 'white', 'applied': False},
            {'operation_id': 'new-1', 'login': 'alpha', 'list': 'white', 'applied': True},
        ]})
        ids = {r[0] for r in self.query("SELECT id FROM watchlist_operations")}
        self.assertEqual(ids, {'old-2', 'legacy', 'new-1'})
        created = self.query(
            "SELECT created_at FROM watchlist_operations WHERE id='new-1'"
        )[0][0]
        self.assertIsInstance(created, int)
        self.assertGreaterEqual(created, int(before))
        self.assertLessEqual(created, int(after))

    def test_storage_migrates_existing_operations_table_additively(self):
        path = os.path.join(self.tmp.name, 'legacy.sqlite3')
        with contextlib.closing(sqlite3.connect(path)) as c:
            c.execute(
                'CREATE TABLE watchlist_operations '
                '(id TEXT PRIMARY KEY, login TEXT NOT NULL, list TEXT NOT NULL)'
            )
            c.execute(
                "INSERT INTO watchlist_operations(id,login,list) VALUES('old','alpha','white')"
            )
            c.commit()
        Storage(path)
        with contextlib.closing(sqlite3.connect(path)) as c:
            columns = [r[1] for r in c.execute('PRAGMA table_info(watchlist_operations)')]
            rows = c.execute(
                'SELECT id,login,list,created_at FROM watchlist_operations'
            ).fetchall()
        self.assertEqual(columns, ['id', 'login', 'list', 'created_at'])
        self.assertEqual(rows, [('old', 'alpha', 'white', None)])

    def test_lists_put_records_created_at_and_prunes_old(self):
        miner.lists_get()
        old = int(time.time() - 31 * 86400)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute(
                "INSERT INTO watchlist_operations(id,login,list,created_at) VALUES(?,?,?,?)",
                ('old-1', 'alpha', 'white', old),
            )
            c.commit()
        before = time.time()
        result = miner.lists_put('beta', {'list': 'white', 'operation_id': 'new-1'})
        after = time.time()
        self.assertTrue(result['applied'])
        rows = self.query("SELECT id,created_at FROM watchlist_operations ORDER BY id")
        self.assertEqual([r[0] for r in rows], ['new-1'])
        self.assertIsInstance(rows[0][1], int)
        self.assertGreaterEqual(rows[0][1], int(before))
        self.assertLessEqual(rows[0][1], int(after))

    def test_lists_batch_requires_matching_profile_header(self):
        from app.services import profiles
        payload = {'operations': [
            {'login': 'gamma', 'list': 'white', 'operation_id': 'op-1'},
        ]}
        with mock.patch.object(profiles, 'active_id', return_value=1):
            for headers in ({}, {'X-Profile-Id': '2'}):
                fake = FakeBatchHandler(headers=headers, payload=payload)
                with self.assertRaises(miner.Problem) as ctx:
                    http_server.Handler.handle_request(fake)
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(fake.body_limits, [])
            self.assertEqual(
                self.query("SELECT count(*) FROM watchlist_operations")[0][0], 0
            )
            fake = FakeBatchHandler(headers={'X-Profile-Id': '1'}, payload=payload)
            status, data = http_server.Handler.handle_request(fake)
        self.assertEqual(status, 200)
        self.assertEqual(fake.body_limits, [1048576])
        self.assertTrue(data['ok'])
        self.assertEqual(data['results'], [{
            'operation_id': 'op-1', 'login': 'gamma', 'list': 'white', 'applied': True,
        }])


if __name__ == '__main__':
    unittest.main()
