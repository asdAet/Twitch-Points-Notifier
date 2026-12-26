"""T3 regression tests: collector uses Storage transactions and shared archive rules."""
import base64
import contextlib
import json
import os
import pathlib
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from app.infrastructure import miner_scripts
from app.infrastructure.storage import Storage
from app.services import collector


def _storage(directory):
    return Storage(os.path.join(directory, 'bot.sqlite3'))


class CollectorContractTests(unittest.TestCase):
    def test_collector_uses_shared_protocol_and_archive_validation(self):
        self.assertEqual(collector.DELETE_PROTOCOL, miner_scripts.DELETE_PROTOCOL)
        self.assertEqual(miner_scripts.DELETE_PROTOCOL, 2)
        self.assertIs(collector.valid_archive_entry, miner_scripts.valid_archive_entry)
        self.assertEqual(collector.ARCHIVE_NAME, miner_scripts.ARCHIVE_NAME)

    def test_collector_source_has_no_ddl_manual_tx_or_connect(self):
        source = pathlib.Path(collector.__file__).read_text(encoding='utf8')
        self.assertNotRegex(source, r'\b(CREATE|ALTER|DROP)\s+(TABLE|TRIGGER)\b')
        self.assertNotIn('BEGIN IMMEDIATE', source)
        self.assertNotIn('sqlite3.connect', source)
        self.assertNotIn('os.umask', source)

    def test_collector_has_no_import_time_umask(self):
        previous = os.umask(0o022)
        try:
            umask = mock.Mock(side_effect=AssertionError('import must not change umask'))
            with mock.patch.object(os, 'umask', umask):
                import importlib
                importlib.reload(collector)
            umask.assert_not_called()
        finally:
            os.umask(previous)

    def test_collector_reads_settings_through_runtime(self):
        import importlib
        env = {
            'BOT_DB': '/tmp/runtime-test.sqlite3',
            'MINER_CONTAINER': 'custom-miner',
            'LOG_RETENTION_DAYS': '-5',
        }
        try:
            with mock.patch.dict(os.environ, env, clear=False):
                importlib.reload(collector)
                self.assertEqual(collector.DB, env['BOT_DB'])
                self.assertEqual(collector.MINER, env['MINER_CONTAINER'])
                self.assertEqual(
                    collector.LOG_RETENTION_DAYS,
                    collector.cfg.LOG_RETENTION_DAYS,
                )
        finally:
            importlib.reload(collector)


class CollectorScanStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.st = _storage(self.tmp.name)

    def _batch(self):
        return json.dumps({
            'reset': False, 'session': 'boot:1', 'id': '1:1', 'offset': 5,
            'eof': True, 'lines': [], 'archive': False, 'archive_entries': [],
        }).encode()

    def test_scan_uses_storage_read_and_tx_without_ddl(self):
        read_calls = []
        tx_calls = []
        original_read, original_tx = self.st.read, self.st.tx

        @contextlib.contextmanager
        def tracked_read():
            read_calls.append(True)
            with original_read() as c:
                yield c

        @contextlib.contextmanager
        def tracked_tx():
            tx_calls.append(True)
            with original_tx() as c:
                yield c

        with mock.patch.object(self.st, 'read', tracked_read), \
                mock.patch.object(self.st, 'tx', tracked_tx), \
                mock.patch.object(collector, '_docker_run', return_value=self._batch()):
            self.assertTrue(collector.scan(self.st))
        self.assertEqual(read_calls, [True])
        self.assertEqual(tx_calls, [True])
        with self.st.read() as c:
            self.assertEqual(self.st.get(c, 'source_status'), 'ok')
            self.assertEqual(self.st.get(c, 'caught_up'), '1')

    def test_scan_relies_on_storage_schema_and_does_not_create_tables(self):
        with self.st.tx() as c:
            c.execute('DROP TABLE channel_online')
        with mock.patch.object(collector, '_docker_run', return_value=self._batch()):
            self.assertTrue(collector.scan(self.st))
        with self.st.read() as c:
            row = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='channel_online'"
            ).fetchone()
            self.assertIsNone(row)
            self.assertEqual(
                self.st.get(c, 'source_status'), collector.cfg.SOURCE_READ_ERROR
            )


class CollectorArchiveStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.st = _storage(self.tmp.name)

    def test_maybe_queue_auto_delete_uses_shared_validation_and_single_tx(self):
        old = {'name': 'miner.log.2000-01-01', 'dev': 1, 'ino': 2, 'mtime': 3, 'size': 4}
        invalid = [
            {'name': 'miner.log.2000-01-01', 'dev': -1, 'ino': 2, 'mtime': 3, 'size': 4},
            {'name': '../miner.log.2000-01-01', 'dev': 1, 'ino': 2, 'mtime': 3, 'size': 4},
            {'name': 'miner.log.2020-13-40', 'dev': 1, 'ino': 2, 'mtime': 3, 'size': 4},
            {'name': 'miner.log.2000-01-01', 'dev': '1', 'ino': 2, 'mtime': 3, 'size': 4},
            'not-a-dict',
        ]
        with self.st.tx() as c:
            self.st.put(c, 'source_status', 'ok')
            self.st.put(c, 'archive_entries', json.dumps([old, *invalid]))

        tx_count = []
        original_tx = self.st.tx

        @contextlib.contextmanager
        def tracked_tx():
            tx_count.append(True)
            with original_tx() as c:
                yield c

        with mock.patch.object(self.st, 'tx', tracked_tx):
            collector.maybe_queue_auto_delete(self.st)
        self.assertEqual(tx_count, [True])
        with self.st.read() as c:
            self.assertEqual(self.st.get(c, 'delete_requested'), '1')
            self.assertEqual(
                json.loads(self.st.get(c, 'archive_delete_payload')), [old]
            )

    def test_maybe_queue_rolls_back_on_write_error(self):
        old = {'name': 'miner.log.2000-01-01', 'dev': 1, 'ino': 2, 'mtime': 3, 'size': 4}
        with self.st.tx() as c:
            self.st.put(c, 'source_status', 'ok')
            self.st.put(c, 'archive_entries', json.dumps([old]))
        original_put = Storage.put

        def failing_put(c, key, val):
            if key == 'auto_delete_next_at':
                raise sqlite3.OperationalError('disk full')
            return original_put(c, key, val)

        with mock.patch.object(Storage, 'put', side_effect=failing_put):
            with self.assertRaises(sqlite3.OperationalError):
                collector.maybe_queue_auto_delete(self.st)
        with self.st.read() as c:
            self.assertEqual(self.st.get(c, 'delete_requested'), '')
            self.assertEqual(self.st.get(c, 'archive_delete_payload'), '')

    def test_delete_archive_reads_then_updates_in_one_tx(self):
        payload = json.dumps([
            {'name': 'miner.log.2000-01-01', 'dev': 1, 'ino': 2,
             'mtime': 3, 'size': 4},
        ])
        with self.st.tx() as c:
            self.st.put(c, 'archive_delete_payload', payload)
            self.st.put(c, 'delete_request_token', 'tok')
            self.st.put(c, 'delete_requested', '1')
            self.st.put(c, 'delete_result', 'api')

        read_count, tx_count = [], []
        original_read, original_tx = self.st.read, self.st.tx

        @contextlib.contextmanager
        def tracked_read():
            read_count.append(True)
            with original_read() as c:
                yield c

        @contextlib.contextmanager
        def tracked_tx():
            tx_count.append(True)
            with original_tx() as c:
                yield c

        outcome = json.dumps({'deleted': 1, 'skipped': 0}).encode()
        with mock.patch.object(self.st, 'read', tracked_read), \
                mock.patch.object(self.st, 'tx', tracked_tx), \
                mock.patch.object(collector, '_docker_run', return_value=outcome):
            collector.delete_archive(self.st)
        self.assertEqual((len(read_count), len(tx_count)), (1, 1))
        with self.st.read() as c:
            self.assertEqual(self.st.get(c, 'delete_requested'), '0')
            self.assertEqual(self.st.get(c, 'archive_delete_payload'), '[]')
            self.assertEqual(self.st.get(c, 'delete_request_token'), '')

    def batch(self, lines=()):
        return json.dumps({
            'reset': False, 'session': 'boot:1', 'id': '1:1', 'offset': 5,
            'eof': True,
            'lines': [base64.b64encode(line.encode()).decode() for line in lines],
            'archive': True, 'archive_entries': [],
        }).encode()

    def test_scan_decodes_remote_batch_and_marks_online(self):
        line = (
            "24/12/26 10:00:00 [set_online]: "
            "Streamer(username=alpha, x=1) is Online!\n"
        )
        # The first scan establishes the session marker; online state from a
        # fresh session is only trusted after priming.
        batches = [self.batch(), self.batch([line])]
        with mock.patch.object(collector, '_docker_run', side_effect=batches):
            self.assertTrue(collector.scan(self.st))
            self.assertTrue(collector.scan(self.st))
        with self.st.read() as c:
            self.assertEqual(
                [tuple(r) for r in c.execute(
                    'SELECT login,state,observed_at FROM channel_online'
                )],
                [('alpha', 'online', '24/12/26 10:00:00')],
            )


if __name__ == '__main__':
    unittest.main()
