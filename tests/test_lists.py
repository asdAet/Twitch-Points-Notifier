"""Focused regression tests for the split lists/config/watches/diagnostics services."""
import contextlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.domain.errors import Problem
from app.infrastructure.storage import Storage
from app.services import miner


CONFIG_ALPHA = (
    b"import twitch_miner\nfrom twitch_miner import Streamer\n"
    b"twitch_miner.mine([Streamer('alpha')])\n"
)
CONFIG_THREE = (
    b"import twitch_miner\nfrom twitch_miner import Streamer\n"
    b"twitch_miner.mine([Streamer('alpha'), Streamer('beta'), Streamer('gamma')])\n"
)


def seed(filename, logins=('alpha', 'beta', 'gamma')):
    storage = Storage(filename)
    with storage.tx() as c:
        for i, login in enumerate(logins):
            c.execute(
                "INSERT INTO channels(id,login,balance,alerts) VALUES(?,?,500,1)",
                (str(i + 1), login),
            )
    return storage


def query(filename, sql, args=()):
    with contextlib.closing(sqlite3.connect(filename)) as c:
        return c.execute(sql, args).fetchall()


class ListsFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.config_path = os.path.join(self.tmp.name, 'run.py')
        with open(self.config_path, 'wb') as f:
            f.write(CONFIG_ALPHA)
        seed(self.db)
        self.patch = mock.patch.multiple(
            miner, DB=self.db, CONFIG=self.config_path
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def read_config(self):
        with open(self.config_path, 'rb') as f:
            return f.read()


class FacadeCompatibilityTests(unittest.TestCase):
    def test_public_names_and_identities_are_preserved(self):
        names = (
            'CONFIG', 'DB', 'MINER', 'OPTIONS', 'LOCK', 'LOGIN', 'OPERATION_ID',
            'OPERATIONS_RETENTION_SECONDS', 'Problem', '_rewrite',
            '_restore_inplace', 'failure_cause', 'restore_inplace',
            'write_inplace', 'login_value', 'operation_id_value', 'list_value',
            'safe_int', 'offset', 'bounds', 'ident', 'parse_config', 'commas',
            'modify', '_file_lock', '_FileMutation', '_config_mutation',
            'config', 'snapshots', 'write_db', 'read_db', 'find_channel',
            'watches_update', 'clear_watches', 'channel_options', 'settings',
            'refresh', 'diagnostics', 'validate_archive_entries',
            'archive_entries', 'archives_prepare', 'archives_delete',
            'archives_list', '_apply_miner_watchlist', 'sync_miner_watchlist',
            'apply_miner_config_state', 'sync_miner_state', 'sync_miner',
            'miner_contains', 'sync_interval', 'reconcile_once',
            'reconciler_loop', 'lists_get', 'white_dates_get',
            'white_dates_import', 'prune_operations', 'lists_put',
            '_validated_batch', '_config_without_logins',
            '_apply_batch_operations', 'lists_batch', 'lists_import',
            'online_status', 'read_bounded', 'docker', 'FILE_LOG',
            'DELETE_PROTOCOL', 'LOG_PATH', 'valid_archive_entry',
            'subprocess', 'os', 'Storage',
        )
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(hasattr(miner, name), name)
        self.assertIs(miner.Problem, Problem)
        self.assertEqual(miner.OPERATIONS_RETENTION_SECONDS, 30 * 86400)
        self.assertEqual(miner.FILE_LOG, miner._miner_diagnostics.FILE_LOG)


class ListsPurgeTests(ListsFixture):
    def test_lists_put_purges_only_on_real_transition_to_black(self):
        with mock.patch.object(
            Storage, 'purge_channel', wraps=Storage.purge_channel
        ) as purge:
            first = miner.lists_put('alpha', {'list': 'black'})
            second = miner.lists_put('alpha', {'list': 'black'})
        self.assertEqual(first, {'ok': True, 'login': 'alpha', 'list': 'black',
                                 'applied': True})
        self.assertEqual(second, {'ok': True, 'login': 'alpha', 'list': 'black',
                                  'applied': True})
        self.assertEqual(purge.call_count, 1)
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(0,)],
        )

    def test_lists_batch_purges_only_new_black_members(self):
        miner.lists_put('alpha', {'list': 'black'})
        with mock.patch.object(
            Storage, 'purge_channel', wraps=Storage.purge_channel
        ) as purge:
            result = miner.lists_batch({'operations': [
                {'login': 'alpha', 'list': 'black', 'operation_id': 'op-2'},
                {'login': 'beta', 'list': 'black', 'operation_id': 'op-3'},
            ]})
        self.assertTrue(all(item['applied'] for item in result['results']))
        self.assertEqual(purge.call_count, 1)
        self.assertEqual(miner.lists_get()['black'], ['alpha', 'beta'])
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(0,)],
        )
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='beta'"),
            [(0,)],
        )

    def test_lists_import_purges_only_new_black_members(self):
        with mock.patch.object(
            Storage, 'purge_channel', wraps=Storage.purge_channel
        ) as purge:
            miner.lists_import({'white': [], 'black': ['alpha']})
            miner.lists_import({'white': [], 'black': ['alpha', 'beta']})
        self.assertEqual(purge.call_count, 2)
        self.assertEqual(miner.lists_get()['black'], ['alpha', 'beta'])

    def test_lists_import_rejects_oversized_payload(self):
        names = [f'user{i}' for i in range(cfg.LIST_IMPORT_LIMIT + 1)]
        with self.assertRaises(miner.Problem) as ctx:
            miner.lists_import({'white': names, 'black': []})
        self.assertEqual(ctx.exception.status, 400)


class WhiteDatesTests(ListsFixture):
    def test_white_dates_import_upserts_whitelisted_names(self):
        miner.lists_put('alpha', {'list': 'white'})
        miner.lists_put('beta', {'list': 'white'})
        before = miner.white_dates_get()
        self.assertEqual(miner.white_dates_import({'dates': {
            'alpha': 946684800000, 'missing': 946684800000,
        }}), {'ok': True})
        after = miner.white_dates_get()
        self.assertEqual(after['alpha']['added_at'], '2000-01-01T00:00:00.000Z')
        self.assertEqual(after['beta'], before['beta'])
        self.assertNotIn('missing', after)
        seq = after['alpha']['seq']
        miner.white_dates_import({'dates': {'alpha': 946684801000}})
        updated = miner.white_dates_get()
        self.assertEqual(updated['alpha']['added_at'], '2000-01-01T00:00:01.000Z')
        self.assertEqual(updated['alpha']['seq'], seq)

    def test_white_dates_import_validates_and_respects_closed_migration(self):
        for payload in (None, {}, {'dates': []}, {'dates': {}, 'extra': 1}):
            with self.subTest(payload=payload):
                with self.assertRaises(miner.Problem) as ctx:
                    miner.white_dates_import(payload)
                self.assertEqual(ctx.exception.status, 400)
        for ms in ('946684800000', 0, 946684799999, 4102444800001, True):
            with self.subTest(ms=ms):
                with self.assertRaises(miner.Problem) as ctx:
                    miner.white_dates_import({'dates': {'alpha': ms}})
                self.assertEqual(ctx.exception.status, 400)
        with Storage.open_tx(self.db) as c:
            Storage.put(c, 'channel_profile_active', '1')
            Storage.put(c, 'channel_profile_date_migration_open', '0')
        with self.assertRaises(miner.Problem) as ctx:
            miner.white_dates_import({'dates': {'alpha': 946684800000}})
        self.assertEqual(ctx.exception.status, 409)


class ConfigRenameTests(ListsFixture):
    def test_config_rename_updates_miner_and_list_invariant(self):
        result = miner.config('edit', 'alpha', {'login': 'delta'})
        self.assertEqual(result, {'ok': True, 'restart_required': True})
        text = self.read_config()
        self.assertNotIn(b"Streamer('alpha')", text)
        self.assertIn(b'Streamer("delta")', text)
        self.assertEqual(miner.lists_get(), {'white': ['delta'], 'black': ['alpha']})
        self.assertEqual(
            query(self.db, "SELECT login FROM miner_config_state"), [('delta',)]
        )
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(0,)],
        )


class MinerWatchesTests(ListsFixture):
    def test_rename_and_remove_watchlist_invariant(self):
        miner.sync_miner_watchlist('alpha', True, 'delta')
        self.assertEqual(miner.lists_get(), {'white': ['delta'], 'black': ['alpha']})
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(0,)],
        )
        miner.sync_miner_watchlist('delta', False)
        self.assertEqual(miner.lists_get(), {'white': [], 'black': ['alpha', 'delta']})
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='beta'"),
            [(1,)],
        )

    def test_sync_miner_state_reconciles_direct_run_py_state(self):
        miner.sync_miner_state(['alpha', 'beta'])
        self.assertEqual(
            set(miner.lists_get()['white']), {'alpha', 'beta'}
        )
        miner.sync_miner_state(['beta'])
        self.assertEqual(miner.lists_get()['black'], ['alpha'])
        self.assertEqual(
            query(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(0,)],
        )


class DiagnosticsTests(ListsFixture):
    def test_diagnostics_accepts_legacy_typed_flags(self):
        with Storage.open_tx(self.db) as c:
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'caught_up', 'yes')
            Storage.put(c, 'online_source_ok', 'yes')
            Storage.put(c, 'heartbeat', str(time.time()))
            Storage.put(c, 'interval', '2')
            Storage.put(c, 'parse_errors', 'bad')
            c.execute(
                "INSERT INTO channel_online(login,state,observed_at,collected_at) "
                "VALUES('alpha','online','now',?)",
                (time.time(),),
            )
        diag = miner.diagnostics()
        self.assertEqual(diag['source_status'], 'ok')
        self.assertIs(diag['caught_up'], True)
        self.assertEqual(diag['parse_errors'], 0)
        online = miner.online_status()
        self.assertEqual(online['source_ready'], True)
        self.assertEqual([row['login'] for row in online['channels']], ['alpha'])

    def test_snapshots_reads_and_filters_channel(self):
        rows = miner.snapshots('ALPHA')
        self.assertEqual([row['login'] for row in rows], ['alpha'])
        self.assertEqual(rows[0]['alerts'], True)
        self.assertEqual(rows[0]['rewards'], [])


if __name__ == '__main__':
    unittest.main()
