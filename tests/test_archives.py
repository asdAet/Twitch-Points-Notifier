"""Direct contract tests for the shared archive service protocol."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from app import config as cfg
from app.domain.errors import Problem
from app.infrastructure.storage import Storage
from app.services import archives, miner


ENTRIES = [
    {'name': 'miner.log.2020-01-01', 'dev': 1, 'ino': 2,
     'mtime': 3, 'size': 4},
]


class ArchiveServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        with Storage(self.db).tx() as c:
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'archive_entries', json.dumps(ENTRIES))
        self.patch = mock.patch.object(miner, 'DB', self.db)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def state(self, *keys):
        with Storage(self.db).read() as c:
            return {key: Storage.get(c, key) for key in keys}

    def test_prepare_requires_shared_delete_protocol(self):
        with mock.patch.object(miner, 'DELETE_PROTOCOL', 1):
            with self.assertRaises(Problem) as ctx:
                archives.archives_prepare()
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.msg, cfg.ERR_DYNAMIC_DELETE_UNSUPPORTED)

    def test_prepare_list_and_delete_use_facade_connections(self):
        with mock.patch.object(
            miner, 'write_db', wraps=miner.write_db
        ) as write_db:
            prepared = archives.archives_prepare()
        write_db.assert_called_once_with()
        self.assertEqual(
            prepared['expires_in_seconds'], cfg.ARCHIVE_CONFIRM_TTL_SECONDS
        )
        self.assertEqual(prepared['archives'], [
            {'name': 'miner.log.2020-01-01', 'size': 4}
        ])
        with mock.patch.object(
            miner, 'read_db', wraps=miner.read_db
        ) as read_db:
            listed = archives.archives_list()
        read_db.assert_called_once_with()
        self.assertEqual(listed['archives'], prepared['archives'])
        self.assertFalse(listed['delete_requested'])
        with mock.patch.object(
            miner, 'write_db', wraps=miner.write_db
        ) as write_db:
            result = archives.archives_delete({'token': prepared['token']})
        write_db.assert_called_once_with()
        self.assertEqual(
            result, {'ok': True, 'status': 'queued', 'count': 1}
        )
        state = self.state(
            'delete_requested', 'archive_delete_payload',
            'delete_request_token', 'delete_result',
            archives.CONFIRMATION_KEY,
        )
        self.assertEqual(state['delete_requested'], '1')
        self.assertEqual(json.loads(state['archive_delete_payload']), ENTRIES)
        self.assertRegex(state['delete_request_token'], r'^[0-9a-f]{32}$')
        self.assertEqual(state['delete_result'], cfg.DELETE_REQUESTED_VIA_API)
        self.assertEqual(state[archives.CONFIRMATION_KEY], '')

    def test_delete_rejects_expired_and_invalid_tokens(self):
        prepared = archives.archives_prepare()
        with Storage(self.db).tx() as c:
            Storage.put(c, archives.CONFIRMATION_KEY, json.dumps({
                'token': prepared['token'],
                'expires': time.time() - 1,
                'entries': ENTRIES,
            }))
        for payload in (
            {'token': prepared['token']},
            {'token': 'wrong'},
            {'token': prepared['token'], 'extra': True},
            'not-a-dict',
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(Problem) as ctx:
                    archives.archives_delete(payload)
                self.assertIn(ctx.exception.status, (400, 409))
        self.assertEqual(self.state('delete_requested')['delete_requested'], '')

    def test_delete_validates_confirmed_entries_before_queueing(self):
        prepared = archives.archives_prepare()
        with Storage(self.db).tx() as c:
            Storage.put(c, archives.CONFIRMATION_KEY, json.dumps({
                'token': prepared['token'],
                'expires': time.time() + 300,
                'entries': [dict(ENTRIES[0], dev=-1)],
            }))
        with self.assertRaises(Problem) as ctx:
            archives.archives_delete({'token': prepared['token']})
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.msg, cfg.ERR_INVALID_ARCHIVE_METADATA)
        self.assertEqual(self.state('delete_requested')['delete_requested'], '')

    def test_delete_reports_pending_deletion(self):
        prepared = archives.archives_prepare()
        with Storage(self.db).tx() as c:
            Storage.put(c, 'delete_requested', '1')
        with self.assertRaises(Problem) as ctx:
            archives.archives_delete({'token': prepared['token']})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.msg, cfg.ERR_DELETE_PENDING)

    def test_clear_confirmation_and_parse_entries(self):
        self.assertEqual(archives.parse_entries(json.dumps(ENTRIES)), ENTRIES)
        self.assertEqual(archives.parse_entries('{broken'), [])
        with Storage(self.db).tx() as c:
            Storage.put(c, archives.CONFIRMATION_KEY, 'pending')
            archives.clear_confirmation(c, Storage)
            self.assertEqual(
                Storage.get(c, archives.CONFIRMATION_KEY), ''
            )

    def test_snapshot_change_invalidates_confirmation(self):
        prepared = archives.archives_prepare()
        changed = [dict(ENTRIES[0], size=5)]
        with Storage(self.db).tx() as c:
            Storage.put(c, 'archive_entries', json.dumps(changed))
        with self.assertRaises(Problem) as ctx:
            archives.archives_delete({'token': prepared['token']})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.msg, cfg.ERR_CONFIRMATION_INVALID)
        self.assertEqual(self.state('delete_requested')['delete_requested'], '')

    def test_expired_record_is_not_active_for_auto_delete(self):
        from app.domain.archives import confirmation_active, confirmation_record
        now = 1000.0
        active = json.dumps(confirmation_record('tok', ENTRIES, now, 300))
        self.assertTrue(confirmation_active(active, now + 299))
        self.assertFalse(confirmation_active(active, now + 300))
        self.assertFalse(confirmation_active(active, now + 301))


if __name__ == '__main__':
    unittest.main()
