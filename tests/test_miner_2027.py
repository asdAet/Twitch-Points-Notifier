"""T2 regression tests: atomic run.py+DB mutations, shared reconcile and archives."""
import contextlib
import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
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


def rows(filename, sql, args=()):
    with contextlib.closing(sqlite3.connect(filename)) as c:
        return c.execute(sql, args).fetchall()


@contextlib.contextmanager
def _real_write_db():
    if not os.path.isfile(miner.DB):
        raise miner.Problem(503, cfg.ERR_DB_UNAVAILABLE)
    try:
        with Storage.open_tx(miner.DB) as c:
            yield c, Storage
    except sqlite3.Error as e:
        raise miner.Problem(503, cfg.ERR_DB_ERROR) from e


@contextlib.contextmanager
def failing_commit_db(original):
    """Delegate to the real write_db, then fail on exit without committing."""
    cm = original()
    c, storage = cm.__enter__()
    try:
        yield c, storage
    except BaseException:
        cm.__exit__(*sys.exc_info())
        raise
    else:
        exc = sqlite3.OperationalError('simulated commit failure')
        cm.__exit__(type(exc), exc, None)
        raise AssertionError('write_db should have converted the commit error')


class MinerFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.config_path = os.path.join(self.tmp.name, 'run.py')
        with open(self.config_path, 'wb') as f:
            f.write(CONFIG_ALPHA)
        seed(self.db)
        self.patches = mock.patch.multiple(
            miner, DB=self.db, CONFIG=self.config_path
        )
        self.patches.start()
        self.addCleanup(self.patches.stop)

    def read_config(self):
        with open(self.config_path, 'rb') as f:
            return f.read()

    def write_config(self, data=CONFIG_ALPHA):
        # Rewrite in place to keep the inode invariant during tests.
        with open(self.config_path, 'r+b') as f:
            f.seek(0)
            f.write(data)
            f.truncate()


class WriteInplaceRollbackTests(unittest.TestCase):
    def test_write_inplace_rollback_failure_is_explicit_and_chained(self):
        old, new = b'original bytes\n', b'new bytes\n'
        with tempfile.NamedTemporaryFile() as f:
            f.write(old)
            f.flush()
            with mock.patch.object(
                miner, '_rewrite', side_effect=OSError('disk full')
            ):
                with self.assertRaises(miner.Problem) as ctx:
                    miner.write_inplace(f, old, new)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.msg, cfg.ERR_FILE_ROLLBACK_FAILED)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn('disk full', str(ctx.exception.__cause__))


class ConfigMutationRollbackTests(MinerFixture):
    def test_config_delete_db_failure_restores_run_py_and_inode(self):
        inode = os.stat(self.config_path).st_ino
        with mock.patch.object(
            miner, 'write_db',
            new=lambda: failing_commit_db(_real_write_db),
        ):
            with self.assertRaises(miner.Problem) as ctx:
                miner.config('delete', 'alpha')
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.msg, cfg.ERR_DB_ERROR)
        self.assertEqual(self.read_config(), CONFIG_ALPHA)
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(
            rows(self.db, "SELECT login,list FROM watchlist_names"), []
        )
        self.assertEqual(
            rows(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(1,)],
        )


class ListsMutationRollbackTests(MinerFixture):
    def setUp(self):
        super().setUp()
        self.write_config(CONFIG_THREE)

    def _failing_db(self):
        return mock.patch.object(
            miner, 'write_db',
            new=lambda: failing_commit_db(_real_write_db),
        )

    def test_lists_put_black_db_failure_restores_file_and_rows(self):
        inode = os.stat(self.config_path).st_ino
        with self._failing_db():
            with self.assertRaises(miner.Problem) as ctx:
                miner.lists_put('alpha', {'list': 'black', 'operation_id': 'op-1'})
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (503, cfg.ERR_DB_ERROR))
        self.assertEqual(self.read_config(), CONFIG_THREE)
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(
            rows(self.db, "SELECT id,login,list FROM watchlist_operations"), []
        )
        self.assertEqual(
            rows(self.db, "SELECT login,list FROM watchlist_names"), []
        )
        self.assertEqual(
            rows(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(1,)],
        )

    def test_lists_batch_commit_failure_restores_file_and_reports_error(self):
        inode = os.stat(self.config_path).st_ino
        payload = {'operations': [
            {'login': 'alpha', 'list': 'black', 'operation_id': 'op-1'},
            {'login': 'beta', 'list': 'white', 'operation_id': 'op-2'},
        ]}
        with self._failing_db():
            with self.assertRaises(miner.Problem) as ctx:
                miner.lists_batch(payload)
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (503, cfg.ERR_DB_ERROR))
        self.assertEqual(self.read_config(), CONFIG_THREE)
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(
            rows(self.db, "SELECT id,login,list FROM watchlist_operations"), []
        )
        self.assertEqual(
            rows(self.db, "SELECT login,list FROM watchlist_names"), []
        )
        self.assertEqual(
            rows(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(1,)],
        )

    def test_lists_batch_rollback_failure_raises_explicit_503(self):
        with self._failing_db(), mock.patch.object(
            miner, '_restore_inplace',
            side_effect=OSError('restore failed'),
        ):
            with self.assertRaises(miner.Problem) as ctx:
                miner.lists_batch({'operations': [
                    {'login': 'alpha', 'list': 'black', 'operation_id': 'op-1'},
                ]})
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.msg, cfg.ERR_FILE_ROLLBACK_FAILED)
        self.assertIsInstance(ctx.exception.__cause__, sqlite3.Error)

    def test_lists_batch_and_import_do_not_call_nested_config(self):
        with mock.patch.object(
            miner, 'config',
            side_effect=AssertionError('nested miner.config must not be called'),
        ):
            miner.lists_put('alpha', {'list': 'black', 'operation_id': 'op-1'})
            miner.lists_batch({'operations': [
                {'login': 'beta', 'list': 'black', 'operation_id': 'op-2'},
            ]})
            miner.lists_import({'white': [], 'black': ['gamma']})
        text = self.read_config()
        self.assertNotIn(b"Streamer('alpha')", text)
        self.assertNotIn(b"Streamer('beta')", text)
        self.assertNotIn(b"Streamer('gamma')", text)

    def test_lists_import_black_db_failure_restores_rewritten_file(self):
        inode = os.stat(self.config_path).st_ino
        with mock.patch.object(
            miner, 'write_db',
            new=lambda: failing_commit_db(_real_write_db),
        ):
            with self.assertRaises(miner.Problem) as ctx:
                miner.lists_import({'white': ['delta'], 'black': ['alpha']})
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (503, cfg.ERR_DB_ERROR))
        self.assertEqual(self.read_config(), CONFIG_THREE)
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(
            rows(self.db, "SELECT login,list FROM watchlist_names ORDER BY login"),
            [],
        )
        self.assertEqual(
            rows(self.db, "SELECT count(*) FROM channels WHERE login='alpha'"),
            [(1,)],
        )


class ReadOnlyRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        seed(self.db)
        self.patch = mock.patch.object(miner, 'DB', self.db)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_read_routes_use_read_only_connection(self):
        with mock.patch.object(
            miner, 'write_db',
            side_effect=AssertionError('GET must not use write_db'),
        ):
            self.assertEqual(miner.lists_get(), {'white': [], 'black': []})
            self.assertEqual(miner.white_dates_get(), {})
            settings = miner.settings()
            options = miner.channel_options('alpha')
            diagnostics = miner.diagnostics()
            online = miner.online_status()
            snapshots = miner.snapshots()
            archives = miner.archives_list()
        self.assertIn('interval', settings)
        self.assertEqual(options['login'], 'alpha')
        self.assertIn('source_status', diagnostics)
        self.assertEqual(online, {'channels': [], 'source_ready': False})
        self.assertEqual(len(snapshots), 3)
        self.assertEqual(archives['archives'], [])


class ArchiveContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        seed(self.db)
        self.patch = mock.patch.object(miner, 'DB', self.db)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_archives_prepare_requires_shared_delete_protocol(self):
        with mock.patch.object(miner, 'DELETE_PROTOCOL', 1):
            with self.assertRaises(miner.Problem) as ctx:
                miner.archives_prepare()
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.msg, cfg.ERR_DYNAMIC_DELETE_UNSUPPORTED)
        source = pathlib.Path(miner.__file__).read_text(encoding='utf8')
        self.assertNotIn('import collector', source)

    def test_archives_delete_validates_confirmed_entries_before_queueing(self):
        entries = [
            {'name': 'miner.log.2020-01-01', 'dev': 1, 'ino': 2,
             'mtime': 3, 'size': 4},
        ]
        with Storage.open_tx(self.db) as c:
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'archive_entries', json.dumps(entries))
        prepared = miner.archives_prepare()
        invalid_variants = [
            [{'name': 'miner.log.2020-01-01', 'dev': -1, 'ino': 2, 'mtime': 3, 'size': 4}],
            [{'name': '../miner.log.2020-01-01', 'dev': 1, 'ino': 2, 'mtime': 3, 'size': 4}],
            [{'name': 'miner.log.2020-01-01', 'dev': '1', 'ino': 2, 'mtime': 3, 'size': 4}],
        ]
        for invalid in invalid_variants:
            with self.subTest(invalid=invalid):
                with Storage.open_tx(self.db) as c:
                    Storage.put(c, 'archive_confirmation', json.dumps({
                        'token': prepared['token'],
                        'expires': 9999999999,
                        'entries': invalid,
                    }))
                with self.assertRaises(miner.Problem) as ctx:
                    miner.archives_delete({'token': prepared['token']})
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.msg, cfg.ERR_INVALID_ARCHIVE_METADATA)
                with Storage.open_tx(self.db) as c:
                    self.assertNotEqual(
                        Storage.get(c, 'delete_requested', '0'), '1'
                    )

    def test_archives_delete_queues_valid_confirmed_entries(self):
        entries = [
            {'name': 'miner.log.2020-01-01', 'dev': 1, 'ino': 2,
             'mtime': 3, 'size': 4},
        ]
        with Storage.open_tx(self.db) as c:
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'archive_entries', json.dumps(entries))
        prepared = miner.archives_prepare()
        result = miner.archives_delete({'token': prepared['token']})
        self.assertEqual(result, {'ok': True, 'status': 'queued', 'count': 1})
        with Storage.open_tx(self.db) as c:
            self.assertEqual(Storage.get(c, 'delete_requested'), '1')
            self.assertEqual(json.loads(
                Storage.get(c, 'archive_delete_payload')), entries)


class SharedReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        seed(self.db)
        self.patch = mock.patch.object(miner, 'DB', self.db)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_apply_miner_config_state_is_shared(self):
        from app.services import profiles
        with mock.patch.object(
            miner, 'apply_miner_config_state',
            wraps=miner.apply_miner_config_state,
        ) as shared:
            miner.sync_miner_state(['alpha'])
            with Storage.open_tx(self.db) as c:
                profiles._reconcile(c, CONFIG_THREE)
        self.assertEqual(shared.call_count, 2)
        self.assertEqual(
            set(miner.lists_get()['white']), {'alpha', 'beta', 'gamma'}
        )

    def test_removed_logins_become_black_and_are_purged(self):
        miner.sync_miner_state(['alpha', 'beta'])
        miner.sync_miner_state(['alpha'])
        self.assertEqual(miner.lists_get(), {'white': ['alpha'], 'black': ['beta']})
        self.assertEqual(
            rows(self.db, "SELECT count(*) FROM channels WHERE login='beta'"), [(0,)]
        )


class ServiceDdlTests(unittest.TestCase):
    def test_services_and_interfaces_have_no_ddl(self):
        app = pathlib.Path(miner.__file__).resolve().parent.parent
        pattern = re.compile(
            r'\b(CREATE|ALTER|DROP)\s+(TABLE|TRIGGER|INDEX)\b', re.IGNORECASE
        )
        offenders = []
        for path in list((app / 'services').rglob('*.py')) + list(
            (app / 'interfaces').rglob('*.py')
        ):
            text = path.read_text(encoding='utf8')
            if pattern.search(text):
                offenders.append(str(path.relative_to(app)))
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    unittest.main()
