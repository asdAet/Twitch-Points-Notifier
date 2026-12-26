"""Foundation (Wave 1) behavioural tests for architecture completion.

All tests are stdlib-only and use mocks or scratch temporary files; no real
Docker, network or browser access is performed.
"""
import ast
import binascii
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app import runtime
from app.bootstrap import env as bootstrap_env
from app.bootstrap import launcher, lifecycle, supervisor
from app.domain import archives, events, logins, modes, parser
from app.domain.errors import Problem
from app.infrastructure import docker, errors, miner_scripts, run_file
from app.infrastructure import storage as storage_module
from app.infrastructure.storage import Storage


class ConfigContractTests(unittest.TestCase):
    def test_static_contract_constants(self):
        self.assertEqual(cfg.LOGIN_MAX_LENGTH, 25)
        self.assertEqual(cfg.OPERATION_ID_MAX_LENGTH, 128)
        self.assertEqual(cfg.PROFILE_NAME_MAX_LENGTH, 80)
        self.assertEqual(cfg.REWARD_ID_MAX_LENGTH, 200)
        self.assertEqual(cfg.INTERVAL_MIN_SECONDS, 1)
        self.assertEqual(cfg.INTERVAL_MAX_SECONDS, 999999999)
        self.assertEqual(cfg.ARCHIVE_CONFIRM_TTL_SECONDS, 300)
        self.assertEqual(cfg.DOCKER_TIMEOUT_SECONDS, 30)
        self.assertEqual(cfg.COLLECTOR_DOCKER_TIMEOUT_SECONDS, 60)
        self.assertGreater(cfg.DOCKER_OUTPUT_LIMIT, 0)

    def test_no_duplicate_top_level_definitions(self):
        path = cfg.__file__
        with open(path, encoding='utf8') as f:
            tree = ast.parse(f.read(), path)
        seen = set()
        duplicates = []
        for node in tree.body:
            names = []
            if isinstance(node, ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names = [node.target.id]
            elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names = [node.name]
            for name in names:
                if name in seen:
                    duplicates.append(name)
                seen.add(name)
        self.assertEqual(duplicates, [])


class RuntimeTests(unittest.TestCase):
    SOURCE = {
        'PATH': '/bin',
        'HOME': '/root',
        'LC_ALL': 'C.UTF-8',
        'SSL_CERT_FILE': '/cert',
        'http_proxy': 'http://proxy',
        'BOT_TOKEN': 'secret-token',
        'TELEGRAM_USER_ID': '42',
        'MINER_API_KEY': 'k' * 32,
        'BOT_DB': '/data/db',
        'MINER_CONFIG': '/config/run.py',
        'MINER_CONTAINER': 'miner',
        'MINER_LOG_PATH': '/logs',
        'LOG_RETENTION_DAYS': '3',
        'MINER_SYNC_INTERVAL': '45',
        'UNRELATED': 'nope',
    }

    def test_roles_are_complete_and_least_privilege(self):
        self.assertEqual(
            set(runtime.ROLE_ENV),
            {'supervisor', 'launcher', 'telegram', 'api', 'collector'},
        )
        self.assertEqual(runtime.BOT_ENV, runtime.TELEGRAM_ENV)
        self.assertEqual(runtime.API_ENV, runtime.ROLE_ENV['api'])
        self.assertEqual(runtime.COLLECTOR_ENV, runtime.ROLE_ENV['collector'])

        collector = runtime.role_env('collector', self.SOURCE)
        for key in ('BOT_TOKEN', 'TELEGRAM_USER_ID', 'MINER_API_KEY',
                    'MINER_CONFIG', 'MINER_LOG_PATH', 'MINER_SYNC_INTERVAL',
                    'UNRELATED'):
            self.assertNotIn(key, collector)
        self.assertEqual(collector['BOT_DB'], '/data/db')
        self.assertEqual(collector['MINER_CONTAINER'], 'miner')
        self.assertIn('PATH', collector)

        telegram = runtime.role_env('telegram', self.SOURCE)
        self.assertEqual(telegram['BOT_TOKEN'], 'secret-token')
        self.assertEqual(telegram['TELEGRAM_USER_ID'], '42')
        self.assertNotIn('MINER_API_KEY', telegram)
        self.assertNotIn('MINER_LOG_PATH', telegram)
        self.assertNotIn('UNRELATED', telegram)

        api = runtime.role_env('api', self.SOURCE)
        self.assertEqual(api['MINER_API_KEY'], 'k' * 32)
        self.assertNotIn('BOT_TOKEN', api)
        self.assertNotIn('TELEGRAM_USER_ID', api)
        self.assertNotIn('MINER_LOG_PATH', api)
        self.assertNotIn('UNRELATED', api)

        launcher_env = runtime.role_env('launcher', self.SOURCE)
        self.assertEqual(launcher_env, telegram)
        self.assertIn('BOT_TOKEN', launcher_env)
        self.assertNotIn('MINER_API_KEY', launcher_env)
        self.assertNotIn('MINER_LOG_PATH', launcher_env)
        self.assertNotIn('UNRELATED', launcher_env)

        supervisor_env = runtime.role_env('supervisor', self.SOURCE)
        self.assertIn('BOT_TOKEN', supervisor_env)
        self.assertIn('MINER_API_KEY', supervisor_env)
        self.assertNotIn('MINER_LOG_PATH', supervisor_env)

    def test_filtered_env_preserves_source_and_accepts_iterables(self):
        source = dict(self.SOURCE)
        result = runtime.filtered_env(
            (name for name in ('BOT_DB',)), source
        )
        self.assertEqual(result['BOT_DB'], '/data/db')
        self.assertIn('PATH', result)
        self.assertIn('SSL_CERT_FILE', result)
        self.assertIn('http_proxy', result)
        self.assertNotIn('BOT_TOKEN', result)
        self.assertEqual(source, self.SOURCE)

    def test_unknown_role_raises_value_error(self):
        with self.assertRaises(ValueError):
            runtime.role_env('unknown', self.SOURCE)

    def test_bounded_environment_helpers(self):
        env = {
            'INT_OK': '12',
            'INT_BAD': 'abc',
            'INT_LOW': '0',
            'INT_HIGH': '1000',
            'FLOAT_OK': '1.5',
            'FLOAT_NAN': 'nan',
            'FLOAT_INF': 'inf',
            'BOOL_YES': ' YES ',
            'BOOL_NO': 'off',
            'BOOL_BAD': 'maybe',
            'STR_VALUE': 'value',
        }
        self.assertEqual(runtime.env_int('INT_OK', 7, environ=env), 12)
        self.assertEqual(runtime.env_int('INT_BAD', 7, environ=env), 7)
        self.assertEqual(
            runtime.env_int('INT_LOW', 7, minimum=1, environ=env), 7
        )
        self.assertEqual(
            runtime.env_int('INT_HIGH', 7, maximum=100, environ=env), 7
        )
        self.assertEqual(runtime.env_int('MISSING', 7, environ=env), 7)
        self.assertEqual(runtime.env_float('FLOAT_OK', 0.0, environ=env), 1.5)
        self.assertEqual(runtime.env_float('FLOAT_NAN', 4.0, environ=env), 4.0)
        self.assertEqual(runtime.env_float('FLOAT_INF', 4.0, environ=env), 4.0)
        self.assertIs(runtime.env_bool('BOOL_YES', False, environ=env), True)
        self.assertIs(runtime.env_bool('BOOL_NO', True, environ=env), False)
        self.assertIs(runtime.env_bool('BOOL_BAD', True, environ=env), True)
        self.assertEqual(runtime.env_str('STR_VALUE', 'd', environ=env), 'value')
        self.assertEqual(runtime.env_str('MISSING', 'd', environ=env), 'd')
        self.assertEqual(
            runtime.env_required('STR_VALUE', environ=env), 'value'
        )
        with self.assertRaises(RuntimeError):
            runtime.env_required('MISSING', environ=env)
        for missing in ('', None):
            broken = dict(env, MISSING=missing)
            with self.assertRaises(RuntimeError):
                runtime.env_required('MISSING', environ=broken)

    def test_known_setting_readers(self):
        with mock.patch.dict(os.environ, self.SOURCE, clear=True):
            self.assertEqual(runtime.bot_db(), '/data/db')
            self.assertEqual(runtime.miner_config(), '/config/run.py')
            self.assertEqual(runtime.miner_container(), 'miner')
            self.assertEqual(runtime.log_retention_days(), 3)
            self.assertEqual(runtime.miner_sync_interval(), 45)
        for bad in ('x', '-1'):
            with self.subTest(retention=bad):
                with mock.patch.dict(
                    os.environ, {'LOG_RETENTION_DAYS': bad}, clear=True
                ):
                    self.assertEqual(
                        runtime.log_retention_days(), cfg.LOG_RETENTION_DAYS
                    )
        with mock.patch.dict(os.environ, {'LOG_RETENTION_DAYS': '0'}, clear=True):
            self.assertEqual(runtime.log_retention_days(), 0)
        for bad in ('0', '-5', 'abc'):
            with self.subTest(interval=bad):
                with mock.patch.dict(
                    os.environ, {'MINER_SYNC_INTERVAL': bad}, clear=True
                ):
                    self.assertEqual(runtime.miner_sync_interval(), 30)


class ProblemAndLoginTests(unittest.TestCase):
    def test_problem_string_and_attributes(self):
        problem = Problem(400, 'bad input')
        self.assertEqual(problem.status, 400)
        self.assertEqual(problem.msg, 'bad input')
        self.assertEqual(str(problem), 'bad input')
        self.assertIsInstance(problem, Exception)

    def test_login_validation(self):
        self.assertTrue(logins.is_valid_login('A'))
        self.assertTrue(logins.is_valid_login('a' * 25))
        for bad in ('', 'a' * 26, 'a-b', 'a.b', 'a b', None, 1, 'ф'):
            with self.subTest(bad=bad):
                self.assertFalse(logins.is_valid_login(bad))
                with self.assertRaises(Problem) as ctx:
                    logins.login_value(bad)
                self.assertEqual((ctx.exception.status, ctx.exception.msg),
                                 (400, cfg.ERR_INVALID_LOGIN))
        self.assertEqual(logins.login_value('SomeUser'), 'someuser')

    def test_operation_id_validation(self):
        self.assertTrue(logins.is_valid_operation_id('op-1_A'))
        self.assertTrue(logins.is_valid_operation_id('x' * 128))
        for bad in ('', 'x' * 129, 'op 1', 'op.1', None, 5):
            with self.subTest(bad=bad):
                self.assertFalse(logins.is_valid_operation_id(bad))
                with self.assertRaises(Problem) as ctx:
                    logins.operation_id_value(bad)
                self.assertEqual((ctx.exception.status, ctx.exception.msg),
                                 (400, cfg.ERR_INVALID_OPERATION_ID))
        self.assertEqual(logins.operation_id_value('Op-A'), 'Op-A')

    def test_list_values(self):
        self.assertEqual(logins.list_value('white'), 'white')
        self.assertEqual(logins.list_value('black'), 'black')
        self.assertEqual(logins.list_value(None), 'none')
        self.assertEqual(logins.list_kind(None), 'none')
        for bad in ('none', 'WHITE', '', 1):
            with self.subTest(bad=bad):
                with self.assertRaises(Problem) as ctx:
                    logins.list_value(bad)
                self.assertEqual(ctx.exception.msg, cfg.ERR_EXPECTED_LIST_VALUE)


class ModesTests(unittest.TestCase):
    def test_defaults_and_resolution(self):
        self.assertEqual(modes.CHANNEL_MODE_KEYS,
                         ('retention', 'aggregate_shortage', 'online_only'))
        self.assertEqual(modes.GLOBAL_MODE_DEFAULTS['retention_global'], 'no')
        self.assertEqual(modes.resolve_mode('yes', 'no'), ('yes', True))
        self.assertEqual(modes.resolve_mode('no', 'yes'), ('no', False))
        self.assertEqual(modes.resolve_mode('inherit', 'yes'), ('inherit', True))
        self.assertEqual(modes.resolve_mode('corrupt', 'yes'), ('inherit', True))
        self.assertEqual(modes.normalize_global_flag('bad', 'no'), 'no')
        self.assertEqual(modes.normalize_global_flag('yes'), 'yes')
        self.assertEqual(modes.channel_mode_key('retention', '42'), 'retention:42')
        with self.assertRaises(ValueError):
            modes.channel_mode_key('nope', '42')

    def test_channel_options_validation(self):
        self.assertEqual(
            modes.validate_channel_options(
                {'alerts': True, 'retention': 'yes'}
            ),
            {'alerts': True, 'retention': 'yes'},
        )
        for bad in (None, {}, [], {'unknown': 1}, {'alerts': 1},
                    {'retention': 'maybe'}, {'online_only': 'on'}):
            with self.subTest(bad=bad):
                with self.assertRaises(Problem) as ctx:
                    modes.validate_channel_options(bad)
                self.assertEqual(ctx.exception.status, 400)

    def test_settings_validation(self):
        self.assertEqual(
            modes.validate_settings({'interval': 1}), {'interval': 1}
        )
        self.assertEqual(
            modes.validate_settings({'interval': 999999999}), {'interval': 999999999}
        )
        self.assertEqual(
            modes.validate_settings({'hide_default_rewards': 'yes'}),
            {'hide_default_rewards': 'yes'},
        )
        for bad in (
            None, {}, {'unknown': 1}, {'interval': 0},
            {'interval': 1000000000}, {'interval': True},
            {'interval': '5'}, {'retention_global': 'inherit'},
            {'reward_price_global': True},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Problem) as ctx:
                    modes.validate_settings(bad)
                self.assertEqual(ctx.exception.status, 400)


class ArchivesTests(unittest.TestCase):
    ENTRY = {'name': 'miner.log.2020-01-02', 'dev': 1, 'ino': 2,
             'mtime': 3, 'size': 4}

    def test_shared_format_and_protocol_identity(self):
        self.assertEqual(archives.DELETE_PROTOCOL, 2)
        self.assertEqual(miner_scripts.DELETE_PROTOCOL, 2)
        self.assertEqual(miner_scripts.ARCHIVE_NAME, archives.ARCHIVE_NAME)
        self.assertIs(miner_scripts.valid_archive_entry, archives.valid_archive_entry)
        self.assertIs(miner_scripts.is_archive_name, archives.is_archive_name)
        self.assertIs(miner_scripts.archive_date, archives.archive_date)

    def test_archive_name_and_date_validation(self):
        self.assertTrue(archives.is_archive_name('miner.log.2024-02-29'))
        self.assertFalse(archives.is_archive_name('miner.log'))
        self.assertTrue(archives.is_archive_name('miner.log.2024-02-30'))
        self.assertFalse(archives.is_archive_name('../miner.log.2024-02-29'))
        self.assertEqual(
            archives.archive_date('miner.log.2024-02-29').isoformat(),
            '2024-02-29',
        )
        self.assertIsNone(archives.archive_date('miner.log.2024-02-30'))
        self.assertIsNone(archives.archive_date('miner.log'))
        self.assertIsNone(archives.archive_date(None))

    def test_archive_entry_shape_and_old_check(self):
        self.assertTrue(archives.valid_archive_entry(self.ENTRY))
        self.assertFalse(archives.valid_archive_entry(
            {**self.ENTRY, 'name': 'miner.log'}
        ))
        self.assertFalse(archives.valid_archive_entry(
            {**self.ENTRY, 'ino': True}
        ))
        self.assertFalse(archives.valid_archive_entry(
            {**self.ENTRY, 'size': -1}
        ))
        self.assertFalse(archives.valid_archive_entry('not-a-dict'))
        invalid_date = {**self.ENTRY, 'name': 'miner.log.2024-02-30'}
        self.assertTrue(archives.valid_archive_entry(invalid_date))
        self.assertFalse(archives.valid_archive_entry(
            invalid_date, require_date=True
        ))
        from datetime import date
        self.assertTrue(archives.is_old_archive_entry(
            self.ENTRY, date(2020, 1, 3)
        ))
        self.assertFalse(archives.is_old_archive_entry(
            self.ENTRY, date(2020, 1, 2)
        ))
        self.assertFalse(archives.is_old_archive_entry(
            invalid_date, date(2030, 1, 1)
        ))

    def test_archive_entry_list_validation_and_parsing(self):
        self.assertEqual(archives.validate_archive_entries([self.ENTRY]), [self.ENTRY])
        for bad in (None, {}, [self.ENTRY, 'bad'], [{'name': 'x'}]):
            with self.subTest(bad=bad):
                with self.assertRaises(Problem) as ctx:
                    archives.validate_archive_entries(bad)
                self.assertEqual(
                    (ctx.exception.status, ctx.exception.msg),
                    (503, cfg.ERR_INVALID_ARCHIVE_METADATA),
                )
        raw = json.dumps([self.ENTRY])
        self.assertEqual(archives.parse_archive_entries(raw), [self.ENTRY])
        self.assertEqual(archives.parse_archive_entries('{broken'), [])
        self.assertEqual(archives.parse_archive_entries(None), [])

    def test_confirmation_contract(self):
        current = [self.ENTRY]
        record = archives.confirmation_record('token', current, 100.0, 600)
        self.assertEqual(record, {
            'token': 'token', 'expires': 700.0, 'entries': current,
        })
        self.assertTrue(archives.confirmation_valid(
            record, 'token', list(current), 100.0, 600
        ))
        self.assertTrue(archives.confirmation_valid(
            record, 'token', list(current), 700.0, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            record, 'token', list(current), 99.0, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            record, 'token', list(current), 700.1, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            record, 'other', list(current), 100.0, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            record, 'token', [], 100.0, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            dict(record, token=''), '', list(current), 100.0, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            dict(record, expires='bad'), 'token', list(current), 100.0, 600
        ))
        self.assertFalse(archives.confirmation_valid(
            None, 'token', list(current), 100.0, 600
        ))

    def test_confirmation_active_json(self):
        active = {'token': 'abc', 'expires': 100, 'entries': [self.ENTRY]}
        self.assertTrue(archives.confirmation_active(
            json.dumps(active), 99
        ))
        self.assertFalse(archives.confirmation_active(
            json.dumps(active), 100
        ))
        self.assertFalse(archives.confirmation_active(
            json.dumps(dict(active, token='')), 99
        ))
        self.assertFalse(archives.confirmation_active(
            json.dumps(dict(active, entries=[])), 99
        ))
        self.assertFalse(archives.confirmation_active('{broken', 99))
        self.assertFalse(archives.confirmation_active('[]', 99))

    def test_remote_script_builders_match_service_constants(self):
        from app.services import collector, miner

        self.assertEqual(miner_scripts.remote_scan_script(), collector.REMOTE)
        self.assertEqual(miner_scripts.delete_archives_script(),
                         collector.DELETE_SCRIPT)
        self.assertEqual(miner_scripts.file_log_script(), miner.FILE_LOG)
        self.assertIn(archives.ARCHIVE_NAME, collector.REMOTE)
        self.assertIn('MINER_LOG_PATH', miner_scripts.LOG_PATH)


class ParserEventTests(unittest.TestCase):
    STAMP = '30/11/26 12:34:56'
    EXPECT_STAMP = '2026-11-30 12:34:56'

    def test_snapshot_event_is_typed_and_tuple_compatible(self):
        req = ("{'operationName': 'ChannelPointsContext', "
               "'variables': {'channelLogin': 'SomeUser'}}")
        resp = json.dumps({
            'data': {'community': {'channel': {
                'id': '12345',
                'self': {'communityPoints': {'balance': 250}},
                'communityPointsSettings': {
                    'customRewards': [{
                        'id': 'r1', 'title': 'Hydrate', 'cost': 100,
                        'isEnabled': True, 'pricingType': 'POINTS',
                    }],
                    'automaticRewards': [],
                },
            }}}
        })
        line = (f"{self.STAMP} DEBUG ChannelPointsContext Data: {req}, "
                f"Status code: 200, Content: {resp}")
        event = parser.parse(line)
        self.assertIsInstance(event, events.SnapshotEvent)
        self.assertIsInstance(event, tuple)
        self.assertEqual(event.kind, 'snapshot')
        self.assertEqual(event.channel_id, '12345')
        self.assertEqual(event.login, 'someuser')
        self.assertEqual(event.balance, 250)
        self.assertEqual(event.stamp, self.EXPECT_STAMP)
        self.assertEqual(
            event,
            ('snapshot', '12345', 'someuser', 250,
             [('r1', 'Hydrate', 100, 1)], self.EXPECT_STAMP),
        )

    def test_balance_event_is_typed(self):
        inner = {'type': 'points-earned',
                 'data': {'balance': {'channel_id': '12345', 'balance': 300}}}
        outer = {'type': 'MESSAGE',
                 'data': {'topic': 'community-points-user-v1.12345',
                          'message': json.dumps(inner)}}
        line = f"{self.STAMP} Received: {json.dumps(outer)}"
        event = parser.parse(line)
        self.assertIsInstance(event, events.BalanceEvent)
        self.assertEqual(
            event, ('balance', '12345', 300, self.EXPECT_STAMP)
        )
        kind, channel_id, balance, stamp = event
        self.assertEqual((kind, channel_id, balance, stamp), tuple(event))

    def test_corrupt_events_return_none(self):
        self.assertIsNone(parser.parse('not a log line'))
        self.assertIsNone(parser.parse(
            f"{self.STAMP} Received: {{not json"
        ))


class InfrastructureErrorMappingTests(unittest.TestCase):
    def test_sqlite_mapping(self):
        error = sqlite3.OperationalError('disk full')
        write_problem = errors.map_sqlite_error(error, write=True)
        read_problem = errors.map_sqlite_error(error, write=False)
        self.assertEqual((write_problem.status, write_problem.msg),
                         (503, cfg.ERR_DB_ERROR))
        self.assertEqual((read_problem.status, read_problem.msg),
                         (503, cfg.ERR_DB_UNAVAILABLE))
        chained = errors.sqlite_problem(error, write=True)
        self.assertIs(chained.__cause__, error)
        self.assertEqual(chained.msg, cfg.ERR_DB_ERROR)

    def test_docker_mapping(self):
        cases = [
            (subprocess.CalledProcessError(1, ['docker']),
             cfg.ERR_DOCKER_FAILED),
            (subprocess.TimeoutExpired('docker', 30),
             cfg.ERR_DOCKER_UNAVAILABLE),
            (OSError('missing docker'), cfg.ERR_DOCKER_UNAVAILABLE),
        ]
        for error, message in cases:
            with self.subTest(error=type(error).__name__):
                problem = errors.map_docker_error(error)
                self.assertEqual((problem.status, problem.msg), (503, message))
                chained = errors.docker_problem(error)
                self.assertIs(chained.__cause__, error)
        original = Problem(503, 'already mapped')
        self.assertIs(errors.map_docker_error(original), original)


class RunFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'run.py')

    def write_bytes(self, data=b'alpha = 1\n'):
        with open(self.path, 'wb') as f:
            f.write(data)
        return self.path

    def read_bytes(self):
        with open(self.path, 'rb') as f:
            return f.read()

    def test_write_inplace_preserves_inode_and_fsyncs(self):
        self.write_bytes(b'old\n')
        inode = os.stat(self.path).st_ino
        calls = []
        real_fsync = os.fsync

        def tracked_fsync(fd):
            calls.append(fd)
            return real_fsync(fd)

        with open(self.path, 'r+b') as f, \
                mock.patch.object(run_file.os, 'fsync', tracked_fsync):
            run_file.write_inplace(f, b'old\n', b'new content\n')
        self.assertEqual(self.read_bytes(), b'new content\n')
        self.assertEqual(os.stat(self.path).st_ino, inode)
        self.assertTrue(calls)

    def test_write_inplace_restores_old_bytes_on_oserror(self):
        self.write_bytes(b'old bytes\n')
        real_fsync = os.fsync
        calls = {'n': 0}

        def flaky_fsync(fd):
            calls['n'] += 1
            if calls['n'] == 1:
                raise OSError('simulated fsync failure')
            return real_fsync(fd)

        with open(self.path, 'r+b') as f, \
                mock.patch.object(run_file.os, 'fsync', flaky_fsync):
            with self.assertRaises(OSError):
                run_file.write_inplace(f, b'old bytes\n', b'new bytes\n')
        self.assertEqual(self.read_bytes(), b'old bytes\n')

    def test_write_inplace_verification_failure_rolls_back(self):
        self.write_bytes(b'old\n')
        real_rewrite = run_file._rewrite
        calls = {'n': 0}

        def bad_first_write(f, data):
            calls['n'] += 1
            if calls['n'] == 1:
                real_rewrite(f, data[:-1])
            else:
                real_rewrite(f, data)

        with open(self.path, 'r+b') as f, \
                mock.patch.object(run_file, '_rewrite', bad_first_write):
            with self.assertRaises(Problem) as ctx:
                run_file.write_inplace(f, b'old\n', b'new\n')
        self.assertEqual(
            (ctx.exception.status, ctx.exception.msg),
            (503, cfg.ERR_WRITE_VERIFICATION),
        )
        self.assertEqual(self.read_bytes(), b'old\n')

    def test_rollback_failure_is_explicit_and_chained(self):
        self.write_bytes(b'old\n')
        with open(self.path, 'r+b') as f, \
                mock.patch.object(
                    run_file, '_rewrite',
                    side_effect=OSError('disk full'),
                ):
            with self.assertRaises(Problem) as ctx:
                run_file.write_inplace(f, b'old\n', b'new\n')
        self.assertEqual(
            (ctx.exception.status, ctx.exception.msg),
            (503, cfg.ERR_FILE_ROLLBACK_FAILED),
        )
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn('disk full', str(ctx.exception.__cause__))

    def test_failure_cause_unwraps_mapped_db_error(self):
        root = sqlite3.OperationalError('database locked')
        mapped = Problem(503, cfg.ERR_DB_ERROR)
        mapped.__cause__ = root
        self.assertIs(run_file.failure_cause(mapped), root)
        other = ValueError('x')
        self.assertIs(run_file.failure_cause(other), other)

    def test_open_locked_and_read_config_errors(self):
        missing = os.path.join(self.tmp.name, 'missing.py')
        with self.assertRaises(Problem) as ctx:
            with run_file.open_locked(missing):
                pass
        self.assertEqual(ctx.exception.msg, cfg.ERR_MINER_NOT_MOUNTED)
        self.write_bytes(b'data\n')
        self.assertEqual(run_file.read_config(self.path), b'data\n')

    def test_file_mutation_detects_concurrent_change_and_unchanged(self):
        self.write_bytes(b'old\n')
        with open(self.path, 'r+b') as f:
            mutation = run_file.FileMutation(f, b'old\n')
            self.assertFalse(mutation.replace(b'old\n'))
            self.assertFalse(mutation.written)
            with open(self.path, 'r+b') as other:
                other.write(b'changed\n')
            with self.assertRaises(Problem) as ctx:
                mutation.replace(b'new\n')
        self.assertEqual(
            (ctx.exception.status, ctx.exception.msg),
            (409, cfg.ERR_CHANGED_CONCURRENTLY),
        )

    def test_config_mutation_restores_on_body_failure(self):
        self.write_bytes(b'old\n')
        inode = os.stat(self.path).st_ino
        with self.assertRaises(ValueError):
            with run_file.config_mutation(self.path) as (mutation, old):
                self.assertEqual(old, b'old\n')
                mutation.replace(b'new\n')
                self.assertEqual(self.read_bytes(), b'new\n')
                raise ValueError('body failed')
        self.assertEqual(self.read_bytes(), b'old\n')
        self.assertEqual(os.stat(self.path).st_ino, inode)

    def test_config_mutation_failed_restore_is_explicit(self):
        self.write_bytes(b'old\n')
        with mock.patch.object(
            run_file, 'restore_inplace', side_effect=OSError('restore failed')
        ):
            with self.assertRaises(Problem) as ctx:
                with run_file.config_mutation(self.path) as (mutation, _):
                    mutation.replace(b'new\n')
                    raise ValueError('original failure')
        self.assertEqual(ctx.exception.msg, cfg.ERR_FILE_ROLLBACK_FAILED)
        self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_parse_and_replace_reparses_before_write(self):
        self.write_bytes(b'old\n')
        seen = []
        with run_file.config_mutation(self.path) as (mutation, _):
            with self.assertRaises(ValueError):
                run_file.parse_and_replace(
                    mutation, b'bad\n',
                    lambda data: seen.append(data) or (_ for _ in ()).throw(
                        ValueError('invalid config')
                    ),
                )
            self.assertFalse(mutation.written)
            run_file.parse_and_replace(
                mutation, b'good\n', lambda data: seen.append(data)
            )
        self.assertEqual(seen, [b'bad\n', b'good\n'])
        self.assertEqual(self.read_bytes(), b'good\n')

    def test_journal_atomic_roundtrip_and_cleanup(self):
        journal = os.path.join(self.tmp.name, 'journal.json')
        self.assertIsNone(run_file.load_journal(journal))
        payload = {'old': run_file.encode_journal_bytes(b'old\n'),
                   'new': run_file.encode_journal_bytes(b'new\n')}
        self.assertEqual(
            run_file.decode_journal_bytes(payload['old']), b'old\n'
        )
        run_file.save_journal(journal, payload)
        self.assertEqual(run_file.load_journal(journal), payload)
        self.assertFalse([
            name for name in os.listdir(self.tmp.name)
            if name.startswith('.journal-')
        ])
        run_file.save_journal(journal, {'v': 2})
        self.assertEqual(run_file.load_journal(journal), {'v': 2})
        with self.assertRaises((TypeError, ValueError)):
            run_file.save_journal(journal, {'bad': object()})
        self.assertEqual(run_file.load_journal(journal), {'v': 2})
        run_file.clear_journal(journal)
        self.assertIsNone(run_file.load_journal(journal))
        run_file.clear_journal(journal)
        with self.assertRaises((ValueError, binascii.Error)):
            run_file.decode_journal_bytes('not base64!')

    def test_journal_save_cleans_temp_on_replace_failure(self):
        journal = os.path.join(self.tmp.name, 'journal.json')
        with mock.patch.object(run_file.os, 'replace', side_effect=OSError('boom')):
            with self.assertRaises(OSError):
                run_file.save_journal(journal, {'v': 1})
        self.assertFalse(os.path.exists(journal))
        self.assertEqual([
            name for name in os.listdir(self.tmp.name)
            if name.startswith('.journal-')
        ], [])


class DockerRunnerTests(unittest.TestCase):
    def test_normalize_argv_rejects_unsafe_inputs(self):
        self.assertEqual(docker.normalize_argv(['ps', '-a']),
                         ['docker', 'ps', '-a'])
        for bad in ('ps', b'ps', [], ['',], ['a', None], ['a', 1],
                    ['a\x00b'], 42):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    docker.normalize_argv(bad)

    def test_run_uses_safe_argv_and_bounded_timeout(self):
        fake = mock.Mock(stdout=b'ok')
        with mock.patch.object(docker.subprocess, 'run',
                               return_value=fake) as run:
            docker.run(['logs', '--tail', '1', 'miner'])
        run.assert_called_once_with(
            ['docker', 'logs', '--tail', '1', 'miner'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=cfg.DOCKER_TIMEOUT_SECONDS,
            check=True,
        )
        with mock.patch.object(docker.subprocess, 'run',
                               return_value=fake) as run:
            docker.run(['logs', 'miner'], input_bytes=None,
                       merge_stderr=True, timeout=5)
        run.assert_called_once_with(
            ['docker', 'logs', 'miner'],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=5,
            check=True,
            input=None,
        )
        with mock.patch.object(docker.subprocess, 'run',
                               return_value=fake) as run:
            docker.run(['exec', '-i', 'miner'], input_bytes=b'in')
        run.assert_called_once_with(
            ['docker', 'exec', '-i', 'miner'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=cfg.DOCKER_TIMEOUT_SECONDS,
            check=True,
            input=b'in',
        )

    def test_run_rejects_bad_timeout(self):
        for timeout in (0, -1, float('nan'), float('inf'), True, '5'):
            with self.subTest(timeout=timeout):
                with self.assertRaises(ValueError):
                    docker.run(['ps'], timeout=timeout)

    def test_output_decodes_and_enforces_limit(self):
        fake = mock.Mock(stdout='привет'.encode('utf8'))
        with mock.patch.object(docker.subprocess, 'run', return_value=fake):
            self.assertEqual(docker.output(['ps']), 'привет')
            self.assertEqual(docker.output(['ps'], decode=False),
                             'привет'.encode('utf8'))
        with mock.patch.object(docker.subprocess, 'run', return_value=fake):
            with self.assertRaises(Problem) as ctx:
                docker.output(['ps'], limit=2)
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn('2', ctx.exception.msg)
        with self.assertRaises(ValueError):
            docker.output(['ps'], limit=-1)

    def test_output_maps_docker_failures(self):
        cases = [
            (subprocess.CalledProcessError(1, ['docker']),
             cfg.ERR_DOCKER_FAILED),
            (subprocess.TimeoutExpired('docker', 30),
             cfg.ERR_DOCKER_UNAVAILABLE),
            (OSError('missing docker'), cfg.ERR_DOCKER_UNAVAILABLE),
        ]
        for error, message in cases:
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(
                    docker.subprocess, 'run', side_effect=error
                ):
                    with self.assertRaises(Problem) as ctx:
                        docker.output(['logs', 'miner'])
                self.assertEqual((ctx.exception.status, ctx.exception.msg),
                                 (503, message))
                self.assertIs(ctx.exception.__cause__, error)

    def test_command_output_compat_wrapper(self):
        fake = mock.Mock(stdout=b'ok')
        with mock.patch.object(docker.subprocess, 'run',
                               return_value=fake) as run:
            self.assertEqual(
                docker.command_output('logs', '--tail', '1', 'miner',
                                      logs=True),
                'ok',
            )
        call = run.call_args
        self.assertEqual(call.args[0],
                         ['docker', 'logs', '--tail', '1', 'miner'])
        self.assertEqual(call.kwargs['stderr'], subprocess.STDOUT)
        self.assertEqual(call.kwargs['timeout'], cfg.DOCKER_TIMEOUT_SECONDS)


class StorageFoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.storage = Storage(self.path)

    def test_typed_bool_int_json_helpers(self):
        with self.storage.tx() as c:
            self.assertIs(Storage.get_bool(c, 'missing', True), True)
            self.assertEqual(Storage.get_int(c, 'missing', 7), 7)
            self.assertEqual(Storage.get_json(c, 'missing', {'a': 1}),
                             {'a': 1})

            Storage.put_bool(c, 'flag_on', True)
            Storage.put_bool(c, 'flag_off', False)
            self.assertEqual(Storage.get(c, 'flag_on'), '1')
            self.assertEqual(Storage.get(c, 'flag_off'), '0')
            self.assertIs(Storage.get_bool(c, 'flag_on', False), True)
            self.assertIs(Storage.get_bool(c, 'flag_off', True), False)
            Storage.put(c, 'legacy_bool', 'YES')
            self.assertIs(Storage.get_bool(c, 'legacy_bool', False), True)
            Storage.put(c, 'broken_bool', 'maybe')
            self.assertIs(Storage.get_bool(c, 'broken_bool', False), False)
            with self.assertRaises(ValueError):
                Storage.put_bool(c, 'bad', 1)

            Storage.put_int(c, 'num', 42)
            self.assertEqual(Storage.get(c, 'num'), '42')
            self.assertEqual(Storage.get_int(c, 'num', 0), 42)
            self.assertEqual(
                Storage.get_int(c, 'num', 0, minimum=50), 0
            )
            self.assertEqual(
                Storage.get_int(c, 'num', 0, maximum=10), 0
            )
            Storage.put(c, 'broken_int', '1.5')
            self.assertEqual(Storage.get_int(c, 'broken_int', 9), 9)
            Storage.put(c, 'huge_int', '9' * 1000)
            self.assertEqual(Storage.get_int(c, 'huge_int', 9), 9)
            with self.assertRaises(ValueError):
                Storage.put_int(c, 'num', True)
            with self.assertRaises(ValueError):
                Storage.put_int(c, 'num', 5, minimum=10)

            value = {'white': ['alpha'], 'nested': [1, None, 'ü']}
            Storage.put_json(c, 'json', value)
            self.assertEqual(Storage.get_json(c, 'json', None), value)
            Storage.put(c, 'broken_json', '{bad')
            self.assertEqual(Storage.get_json(c, 'broken_json', []), [])

    def test_storage_modes_use_pure_domain_rules(self):
        with self.storage.tx() as c:
            c.execute(
                "INSERT INTO channels(id,login,balance,alerts) VALUES('1','alpha',0,1)"
            )
            self.assertEqual(Storage.retention(c, '1'), ('inherit', False))
            Storage.put(c, 'retention:1', 'corrupt')
            self.assertEqual(Storage.retention(c, '1'), ('inherit', False))
            Storage.set_channel_mode(c, '1', 'retention', 'yes')
            self.assertEqual(Storage.retention(c, '1'), ('yes', True))
            Storage.set_global_mode(c, 'retention_global', 'yes')
            self.assertEqual(Storage.retention(c, '1'), ('yes', True))
            Storage.put(c, 'retention_global', 'bad')
            self.assertEqual(Storage.retention(c, '1'), ('yes', True))
            with self.assertRaises(ValueError):
                Storage.set_channel_mode(c, '1', 'retention', 'maybe')
            with self.assertRaises(ValueError):
                Storage.set_global_mode(c, 'retention_global', 'inherit')

    def test_migrations_are_idempotent_and_reads_do_not_create(self):
        Storage(self.path)
        missing = os.path.join(self.tmp.name, 'missing.sqlite3')
        with self.assertRaises(sqlite3.OperationalError):
            with Storage.open_read(missing):
                pass
        self.assertFalse(os.path.exists(missing))
        with Storage.open_read(self.path) as c:
            self.assertEqual(
                c.execute('PRAGMA user_version').fetchone()[0],
                storage_module.SCHEMA_VERSION,
            )

    def test_typed_helpers_roundtrip_inside_open_tx(self):
        with Storage.open_tx(self.path) as c:
            Storage.put_json(c, 'list', [1, 2])
        with Storage.open_read(self.path) as c:
            self.assertEqual(Storage.get_json(c, 'list'), [1, 2])


class FakeChild:
    def __init__(self, poll_value=None, wait_timeouts=0):
        self.poll_value = poll_value
        self.wait_timeouts = wait_timeouts
        self.terminated = 0
        self.killed = 0
        self.wait_calls = []

    def poll(self):
        return self.poll_value

    def terminate(self):
        self.terminated += 1

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if timeout is not None and self.wait_timeouts:
            self.wait_timeouts -= 1
            raise subprocess.TimeoutExpired('child', timeout)
        return 0


class BootstrapLifecycleTests(unittest.TestCase):
    def test_role_constants_and_env_delegation(self):
        self.assertEqual(launcher.COLLECTOR_ENV, runtime.COLLECTOR_ENV)
        self.assertEqual(launcher.BOT_ENV, runtime.TELEGRAM_ENV)
        self.assertEqual(supervisor.MINER_API_ENV, runtime.API_ENV)
        self.assertIs(bootstrap_env.filtered_env, runtime.filtered_env)
        self.assertIs(bootstrap_env.BASE_ENV_PREFIXES,
                      runtime.BASE_ENV_PREFIXES)

    def test_stop_state_and_signal_installation(self):
        state = lifecycle.StopState()
        self.assertFalse(state.stopping)
        state.handle(15, None)
        self.assertTrue(state.stopping)

        handlers = {}
        with mock.patch.object(
            lifecycle.signal, 'signal',
            side_effect=lambda signum, handler: handlers.__setitem__(
                signum, handler
            ),
        ):
            lifecycle.install_stop_signals(state.handle)
        self.assertEqual(set(handlers), {lifecycle.signal.SIGTERM,
                                         lifecycle.signal.SIGINT})
        handlers[lifecycle.signal.SIGTERM](lifecycle.signal.SIGTERM, None)
        self.assertTrue(state.stopping)

    def test_private_umask(self):
        with mock.patch.object(lifecycle.os, 'umask') as umask:
            lifecycle.set_private_umask()
        umask.assert_called_once_with(0o077)

    def test_terminate_children_terminates_then_kills_on_timeout(self):
        slow = FakeChild(wait_timeouts=1)
        fast = FakeChild()
        exited = FakeChild(poll_value=0)
        lifecycle.terminate_children([slow, fast, exited], 12)
        self.assertEqual(exited.terminated, 0)
        self.assertEqual(exited.wait_calls, [12])
        self.assertEqual(slow.terminated, 1)
        self.assertEqual(slow.killed, 1)
        self.assertEqual(slow.wait_calls, [12, None])
        self.assertEqual(fast.terminated, 1)
        self.assertEqual(fast.killed, 0)
        self.assertEqual(fast.wait_calls, [12])

    def test_supervise_children_cleans_up_on_exception(self):
        child = FakeChild()
        with self.assertRaises(RuntimeError):
            with lifecycle.supervise_children(5) as children:
                children.append(child)
                raise RuntimeError('boom')
        self.assertEqual(child.terminated, 1)
        self.assertEqual(child.wait_calls, [5])


if __name__ == '__main__':
    unittest.main()
