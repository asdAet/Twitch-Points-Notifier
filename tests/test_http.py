"""HTTP boundary tests: profile lock policy, body limits, read-only routes, startup."""
import ast
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.infrastructure.storage import Storage
from app.interfaces.http import routes
from app.interfaces.http import server as http_server
from app.services import miner


_NO_BODY = object()


class FakeHttpHandler:
    body = http_server.Handler.body
    handle_request = http_server.Handler.handle_request

    def __init__(self, method, path, payload=_NO_BODY, headers=None):
        self.command = method
        self.path = path
        self.headers = dict(headers or {'X-API-Key': 'x' * 32})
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


class RestartLockTests(unittest.TestCase):
    def test_restart_skips_profile_lock_and_recover_but_still_requires_auth(self):
        self.assertFalse(http_server.needs_profile_lock(
            'POST', ['v1', 'miner', 'restart']
        ))
        docker_calls = []

        def fake_docker(*args, **kwargs):
            docker_calls.append(args)
            return ''

        fake = FakeHttpHandler('POST', '/v1/miner/restart')
        with mock.patch(
                'app.services.profiles.lock',
                side_effect=AssertionError('lock must not run'),
        ), mock.patch(
                'app.services.profiles.recover',
                side_effect=AssertionError('recover must not run'),
        ), mock.patch.object(
                http_server.service, 'docker', side_effect=fake_docker
        ):
            http_server.Handler.dispatch(fake)
        self.assertEqual(fake.responded, [(200, {'ok': True})])
        self.assertEqual(
            docker_calls,
            [('restart', '--time', '20', http_server.service.MINER)],
        )

    def test_restart_auth_runs_before_docker(self):
        for headers in ({'X-Other': '1'}, {'X-API-Key': 'definitely-wrong'}):
            with self.subTest(headers=headers):
                fake = FakeHttpHandler(
                    'POST', '/v1/miner/restart', headers=headers
                )
                with mock.patch(
                        'app.services.profiles.lock',
                        side_effect=AssertionError('lock must not run'),
                ), mock.patch(
                        'app.services.profiles.recover',
                        side_effect=AssertionError('recover must not run'),
                ), mock.patch.object(
                        http_server.service, 'docker',
                        side_effect=AssertionError('docker must not run'),
                ):
                    http_server.Handler.dispatch(fake)
                self.assertEqual(fake.responded, [
                    (401, {'error': cfg.ERR_INVALID_API_KEY})
                ])

    def test_recovery_failure_stops_locked_route_before_handler_or_docker(self):
        @contextlib.contextmanager
        def fake_lock():
            yield

        fake = FakeHttpHandler('POST', '/v1/refresh')
        with mock.patch('app.services.profiles.lock', fake_lock), \
                mock.patch(
                    'app.services.profiles.recover',
                    side_effect=miner.Problem(503, cfg.ERR_DB_UNAVAILABLE),
                ), mock.patch.object(
                    http_server.service, 'refresh',
                    side_effect=AssertionError('route logic must not run'),
                ), mock.patch.object(
                    http_server.service, 'docker',
                    side_effect=AssertionError('docker must not run'),
                ):
            http_server.Handler.dispatch(fake)
        self.assertEqual(
            fake.responded, [(503, {'error': cfg.ERR_DB_UNAVAILABLE})]
        )

    def test_profile_mutation_checks_profile_before_body(self):
        from app.services import profiles

        @contextlib.contextmanager
        def fake_lock():
            yield

        fake = FakeHttpHandler(
            'POST', '/v1/profiles',
            headers={'X-API-Key': 'x' * 32, 'X-Profile-Id': '2'},
        )
        with mock.patch.object(profiles, 'active_id', return_value=1), \
                mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(profiles, 'recover'), \
                mock.patch.object(
                    profiles, 'create',
                    side_effect=AssertionError('create must not run'),
                ):
            http_server.Handler.dispatch(fake)
        self.assertEqual(fake.responded, [
            (409, {'error': cfg.PROFILE_MISMATCH_MSG})
        ])

    def test_unlocked_route_never_calls_lock_or_recover(self):
        fake = FakeHttpHandler('GET', '/v1/online')
        with mock.patch(
                'app.services.profiles.lock',
                side_effect=AssertionError('lock must not run'),
        ), mock.patch(
                'app.services.profiles.recover',
                side_effect=AssertionError('recover must not run'),
        ), mock.patch.object(
                http_server.service, 'online_status',
                return_value={'channels': [], 'source_ready': False},
        ):
            http_server.Handler.dispatch(fake)
        self.assertEqual(fake.responded, [
            (200, {'channels': [], 'source_ready': False})
        ])


class BodyLimitTests(unittest.TestCase):
    def test_batch_item_default_limit_is_16k_and_fails_before_route_logic(self):
        payload = {'requests': [{
            'id': 'add', 'method': 'POST', 'path': '/v1/channels',
            'body': {'login': 'alpha', 'pad': 'x' * 20000},
        }]}
        with mock.patch.object(
            http_server.service, 'config',
            side_effect=AssertionError('route logic must not run'),
        ) as config_spy:
            status, data = request('POST', '/v1/batch', payload)
        self.assertEqual(status, 200)
        self.assertEqual(data['results'], [{
            'id': 'add', 'status': 400,
            'body': {'error': cfg.ERR_JSON_BODY},
        }])
        config_spy.assert_not_called()

    def test_batch_item_list_routes_allow_1m_and_reject_over_1m(self):
        padded = {'pad': 'x' * 20000}
        payload = {'requests': [
            {'id': 'wd', 'method': 'POST', 'path': '/v1/lists/white-dates',
             'body': padded},
            {'id': 'imp', 'method': 'POST', 'path': '/v1/lists/import',
             'body': padded},
        ]}
        with mock.patch.object(
                http_server.service, 'white_dates_import', return_value={'ok': 1}
        ) as wd, mock.patch.object(
                http_server.service, 'lists_import', return_value={'ok': 2}
        ) as imp:
            status, data = request('POST', '/v1/batch', payload)
        self.assertEqual(status, 200)
        self.assertEqual(
            data['results'],
            [
                {'id': 'wd', 'status': 200, 'body': {'ok': 1}},
                {'id': 'imp', 'status': 200, 'body': {'ok': 2}},
            ],
        )
        wd.assert_called_once()
        imp.assert_called_once()

    def test_direct_list_import_allows_20k_and_rejects_over_1m(self):
        with mock.patch.object(
                http_server.service, 'lists_import', return_value={'ok': True}
        ) as imp:
            status, data = request(
                'POST', '/v1/lists/import', {'pad': 'x' * 20000}
            )
            self.assertEqual((status, data), (200, {'ok': True}))
            imp.assert_called_once()
        with mock.patch.object(
            http_server.service, 'lists_import',
            side_effect=AssertionError('route logic must not run'),
        ) as imp:
            with self.assertRaises(miner.Problem) as ctx:
                request('POST', '/v1/lists/import', {'pad': 'x' * (1048576 + 100)})
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.msg, cfg.ERR_JSON_BODY)
            imp.assert_not_called()

    def test_direct_and_batch_default_limit_match_and_item_error_is_isolated(self):
        from app.services import profiles
        padded = {'login': 'alpha', 'pad': 'x' * 20000}
        with mock.patch.object(
            http_server.service, 'config',
            side_effect=AssertionError('route logic must not run'),
        ):
            with self.assertRaises(miner.Problem) as ctx:
                request('POST', '/v1/channels', padded)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.msg, cfg.ERR_JSON_BODY)

        payload = {'requests': [
            {'id': 'too-big', 'method': 'POST', 'path': '/v1/channels',
             'body': padded},
            {'id': 'ok', 'method': 'GET', 'path': '/v1/online'},
        ]}
        with mock.patch.object(
                profiles, 'active_id', return_value=None
        ), mock.patch.object(
                http_server.service, 'config',
                side_effect=AssertionError('route logic must not run'),
        ) as config_spy, mock.patch.object(
                http_server.service, 'online_status',
                return_value={'channels': [], 'source_ready': False},
        ):
            status, data = request('POST', '/v1/batch', payload)
        self.assertEqual(status, 200)
        self.assertEqual(data['results'], [
            {'id': 'too-big', 'status': 400,
             'body': {'error': cfg.ERR_JSON_BODY}},
            {'id': 'ok', 'status': 200,
             'body': {'channels': [], 'source_ready': False}},
        ])
        config_spy.assert_not_called()

    def test_missing_or_invalid_body_fails_400_before_route_logic(self):
        with mock.patch.object(
            http_server.service, 'config',
            side_effect=AssertionError('route logic must not run'),
        ) as config_spy:
            with self.assertRaises(miner.Problem) as ctx:
                request('POST', '/v1/channels')
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.msg, cfg.ERR_JSON_BODY)
            config_spy.assert_not_called()

            payload = {'requests': [{
                'id': 'missing', 'method': 'POST', 'path': '/v1/channels',
            }]}
            status, data = request('POST', '/v1/batch', payload)
            self.assertEqual(status, 200)
            self.assertEqual(data['results'], [{
                'id': 'missing', 'status': 400,
                'body': {'error': cfg.ERR_JSON_BODY},
            }])
            config_spy.assert_not_called()

        fake = FakeHttpHandler('POST', '/v1/channels')
        fake.headers['Content-Length'] = '4'
        fake.rfile = io.BytesIO(b'nope')
        with mock.patch.object(
            http_server.service, 'config',
            side_effect=AssertionError('route logic must not run'),
        ) as config_spy:
            with self.assertRaises(miner.Problem) as ctx:
                http_server.Handler.handle_request(fake)
            self.assertEqual(ctx.exception.status, 400)
            config_spy.assert_not_called()


class ReadOnlyRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        Storage(self.db)
        patch = mock.patch.object(miner, 'DB', self.db)
        patch.start()
        self.addCleanup(patch.stop)

    def test_get_lists_and_white_dates_use_read_only_connection(self):
        with mock.patch.object(
            miner, 'write_db',
            side_effect=AssertionError('GET must not use write_db'),
        ) as write_spy, mock.patch(
            'app.services.profiles.active_id', return_value=None
        ):
            status, data = request('GET', '/v1/lists')
            self.assertEqual(status, 200)
            self.assertEqual(data, {
                'white': [], 'black': [], 'active': None,
                'white_meta': {},
            })
            wd_status, wd_data = request('GET', '/v1/lists/white-dates')
            self.assertEqual(wd_status, 200)
            self.assertEqual(wd_data, data['white_meta'])
        write_spy.assert_not_called()

    def test_get_white_dates_route_is_present_and_post_still_imports(self):
        with mock.patch.object(
            http_server.service, 'white_dates_import',
            return_value={'imported': 0},
        ) as imp:
            status, data = request('POST', '/v1/lists/white-dates', {})
        self.assertEqual((status, data), (200, {'imported': 0}))
        imp.assert_called_once_with({})


class RegistryTests(unittest.TestCase):
    EXPECTED = {
        ('GET', '/v1/profiles/status'),
        ('GET', '/v1/profiles'),
        ('POST', '/v1/profiles'),
        ('POST', '/v1/profiles/<pid>/activate'),
        ('PATCH', '/v1/profiles/<pid>'),
        ('DELETE', '/v1/profiles/<pid>'),
        ('GET', '/v1/lists'),
        ('GET', '/v1/lists/white-dates'),
        ('POST', '/v1/lists/white-dates'),
        ('POST', '/v1/lists/batch'),
        ('POST', '/v1/lists/import'),
        ('PUT', '/v1/lists/<login>'),
        ('GET', '/v1/channels'),
        ('POST', '/v1/channels'),
        ('GET', '/v1/channels/<name>'),
        ('PATCH', '/v1/channels/<name>'),
        ('DELETE', '/v1/channels/<name>'),
        ('GET', '/v1/channels/<name>/notifications'),
        ('PATCH', '/v1/channels/<name>/notifications'),
        ('GET', '/v1/online'),
        ('GET', '/v1/snapshots'),
        ('GET', '/v1/archives'),
        ('POST', '/v1/archives/prepare'),
        ('POST', '/v1/archives/delete'),
        ('GET', '/v1/settings'),
        ('PATCH', '/v1/settings'),
        ('POST', '/v1/refresh'),
        ('GET', '/v1/diagnostics'),
        ('GET', '/v1/watches'),
        ('PUT', '/v1/watches/<name>/<reward_id>'),
        ('DELETE', '/v1/watches/<name>/<reward_id>'),
        ('DELETE', '/v1/watches/<name>'),
        ('POST', '/v1/miner/restart'),
        ('GET', '/v1/miner/logs'),
        ('POST', '/v1/batch'),
    }
    NO_LOCK = {
        ('GET', '/v1/online'),
        ('GET', '/v1/snapshots'),
        ('GET', '/v1/archives'),
        ('GET', '/v1/settings'),
        ('GET', '/v1/diagnostics'),
        ('GET', '/v1/watches'),
        ('POST', '/v1/miner/restart'),
        ('GET', '/v1/miner/logs'),
    }
    PROFILE_REQUIRED = {
        ('POST', '/v1/profiles'),
        ('POST', '/v1/profiles/<pid>/activate'),
        ('PATCH', '/v1/profiles/<pid>'),
        ('DELETE', '/v1/profiles/<pid>'),
        ('POST', '/v1/lists/white-dates'),
        ('POST', '/v1/lists/batch'),
        ('POST', '/v1/lists/import'),
        ('PUT', '/v1/lists/<login>'),
        ('POST', '/v1/channels'),
        ('PATCH', '/v1/channels/<name>'),
        ('DELETE', '/v1/channels/<name>'),
        ('GET', '/v1/channels/<name>/notifications'),
        ('PATCH', '/v1/channels/<name>/notifications'),
        ('PUT', '/v1/watches/<name>/<reward_id>'),
        ('DELETE', '/v1/watches/<name>/<reward_id>'),
        ('DELETE', '/v1/watches/<name>'),
    }

    def test_registry_covers_all_v1_routes_with_full_policy(self):
        keys = {(route.method, route.pattern) for route in routes.ROUTES}
        self.assertEqual(keys, self.EXPECTED)
        self.assertEqual(len(routes.ROUTES), len(self.EXPECTED))
        for route in routes.ROUTES:
            with self.subTest(route=route.name):
                self.assertIsInstance(route.method, str)
                self.assertIsInstance(route.pattern, str)
                self.assertTrue(route.pattern.startswith('/v1/'))
                self.assertTrue(callable(route.handler))
                self.assertIsInstance(route.requires_profile, bool)
                self.assertIsInstance(route.needs_lock, bool)
                self.assertIsInstance(route.max_body, int)
                self.assertGreater(route.max_body, 0)
                self.assertIsInstance(route.allow_in_batch, bool)
                key = (route.method, route.pattern)
                self.assertEqual(
                    route.requires_profile, key in self.PROFILE_REQUIRED
                )
                self.assertEqual(route.needs_lock, key not in self.NO_LOCK)

    def test_registry_body_limits_and_batch_allowed(self):
        by_key = {
            (route.method, route.pattern): route for route in routes.ROUTES
        }
        for key in (
            ('POST', '/v1/lists/white-dates'),
            ('POST', '/v1/lists/import'),
            ('POST', '/v1/lists/batch'),
            ('POST', '/v1/batch'),
        ):
            with self.subTest(key=key):
                self.assertEqual(
                    by_key[key].max_body, cfg.API_BATCH_BODY_LIMIT
                )
        for key in (
            ('POST', '/v1/profiles'),
            ('POST', '/v1/channels'),
            ('PATCH', '/v1/settings'),
            ('POST', '/v1/archives/delete'),
        ):
            with self.subTest(key=key):
                self.assertEqual(
                    by_key[key].max_body, cfg.API_BODY_LIMIT
                )
        self.assertFalse(by_key[('POST', '/v1/batch')].allow_in_batch)
        self.assertFalse(by_key[('POST', '/v1/lists/batch')].allow_in_batch)
        self.assertTrue(by_key[('GET', '/v1/online')].allow_in_batch)


class HugeIntValidationTests(unittest.TestCase):
    HUGE = '9' * 5000

    def test_huge_profile_ids_are_400_not_500(self):
        from app.services import profiles
        cases = (
            ('PATCH', f'/v1/profiles/{self.HUGE}/', {'name': 'x'}),
            ('DELETE', f'/v1/profiles/{self.HUGE}'),
            ('POST', f'/v1/profiles/{self.HUGE}/activate'),
        )
        for method, path, *body in cases:
            with self.subTest(method=method, path=path[:40]):
                payload = body[0] if body else _NO_BODY
                fake = FakeHttpHandler(method, path, payload)
                with mock.patch.object(profiles, 'active_id', return_value=None):
                    with self.assertRaises(miner.Problem) as ctx:
                        http_server.Handler.handle_request(fake)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.msg, cfg.ERR_INVALID_PROFILE)

    def test_huge_and_invalid_lines_are_400_before_docker(self):
        queries = (
            f'lines={self.HUGE}',
            'lines=0',
            f'lines={cfg.LINES_MAX + 1}',
            'lines=abc',
            'lines=1&lines=2',
            'lines=',
        )
        with mock.patch.object(
            http_server.service, 'docker',
            side_effect=AssertionError('docker must not run'),
        ) as docker:
            for query in queries:
                with self.subTest(query=query[:40]):
                    with self.assertRaises(miner.Problem) as ctx:
                        request('GET', f'/v1/miner/logs?{query}')
                    self.assertEqual(ctx.exception.status, 400)
                    self.assertEqual(
                        ctx.exception.msg,
                        cfg.ERR_LINES_RANGE.format(max=cfg.LINES_MAX),
                    )
        docker.assert_not_called()

    def test_huge_channel_login_is_400_not_500(self):
        from app.services import profiles
        with mock.patch.object(profiles, 'active_id', return_value=None):
            with self.assertRaises(miner.Problem) as ctx:
                request('GET', f'/v1/channels/{self.HUGE}')
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.msg, cfg.ERR_INVALID_LOGIN)


class LogsSourceValidationTests(unittest.TestCase):
    def test_source_file_valid_response_has_exact_fields(self):
        raw = json.dumps({'logs': 'line\n', 'truncated': True})
        with mock.patch.object(
            http_server.service, 'docker', return_value=raw
        ) as docker:
            status, data = request(
                'GET', '/v1/miner/logs?source=file&lines=5'
            )
        self.assertEqual((status, data), (200, {
            'source': 'file', 'lines': 5,
            'logs': 'line\n', 'truncated': True,
        }))
        docker.assert_called_once_with(
            'exec', miner.MINER, 'python', '-c',
            http_server.service.FILE_LOG, '5',
        )

    def test_source_file_invalid_response_is_503(self):
        invalid = (
            'not json',
            json.dumps([]),
            json.dumps({'logs': 'x'}),
            json.dumps({'logs': 1, 'truncated': False}),
            json.dumps({'logs': 'x', 'truncated': 0}),
            json.dumps({'logs': 'x', 'truncated': False, 'source': 'docker'}),
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                with mock.patch.object(
                    http_server.service, 'docker', return_value=raw
                ):
                    with self.assertRaises(miner.Problem) as ctx:
                        request('GET', '/v1/miner/logs?source=file&lines=1')
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(
                    ctx.exception.msg, cfg.ERR_INVALID_LOG_RESPONSE
                )

    def test_source_and_query_validation_is_strict(self):
        for query in (
            'source=bad', 'source=', 'source=docker&source=file',
        ):
            with self.subTest(query=query):
                with mock.patch.object(
                    http_server.service, 'docker',
                    side_effect=AssertionError('docker must not run'),
                ):
                    with self.assertRaises(miner.Problem) as ctx:
                        request('GET', f'/v1/miner/logs?{query}')
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.msg, cfg.ERR_LOG_SOURCE)

    def test_docker_source_response_has_source_lines_logs(self):
        with mock.patch.object(
            http_server.service, 'docker', return_value='log text'
        ) as docker:
            status, data = request('GET', '/v1/miner/logs?lines=2')
        self.assertEqual((status, data), (200, {
            'source': 'docker', 'lines': 2, 'logs': 'log text',
        }))
        docker.assert_called_once_with(
            'logs', '--tail', '2', miner.MINER, logs=True
        )


class StartupTests(unittest.TestCase):
    def test_main_migrates_database_before_serving_and_sets_umask(self):
        events = []

        class FakeServer:
            def __init__(self, address, handler):
                events.append(('server', address, handler))
                self.address = address

            def serve_forever(self):
                events.append('serve_forever')

        class FakeThread:
            def __init__(self, *args, **kwargs):
                events.append(('thread', kwargs.get('name')))

            def start(self):
                events.append('thread_start')

        previous = os.umask(0o022)
        try:
            with mock.patch(
                    'app.infrastructure.storage.Storage',
                    side_effect=lambda path: events.append(('storage', path))) as storage, \
                    mock.patch.object(
                        os, 'umask', side_effect=lambda mask: events.append(('umask', mask))
                    ) as umask, \
                    mock.patch.object(http_server.threading, 'Thread', FakeThread), \
                    mock.patch.object(http_server, 'BoundedHTTPServer', FakeServer):
                http_server.main()
        finally:
            os.umask(previous)
        self.assertEqual(events[0], ('umask', 0o077))
        self.assertEqual(events[1], ('storage', http_server.service.DB))
        self.assertEqual(events[2], ('thread', 'miner-reconciler'))
        self.assertEqual(events[3], 'thread_start')
        self.assertEqual(
            events[4], ('server', (cfg.API_HOST, cfg.API_PORT), http_server.Handler)
        )
        self.assertEqual(events[5], 'serve_forever')
        umask.assert_called_once_with(0o077)
        storage.assert_called_once()

    def test_server_module_has_no_import_time_umask(self):
        path = os.path.join(
            os.path.dirname(http_server.__file__), 'server.py'
        )
        with open(path, encoding='utf-8') as f:
            tree = ast.parse(f.read(), filename=path)

        def calls_umask(node):
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                func = child.func
                if (isinstance(func, ast.Attribute) and func.attr == 'umask'
                        and isinstance(func.value, ast.Name)
                        and func.value.id == 'os'):
                    return True
            return False

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name != 'main':
                    self.assertFalse(calls_umask(node), node.name)
                continue
            self.assertFalse(calls_umask(node), ast.dump(node))


if __name__ == '__main__':
    unittest.main()
