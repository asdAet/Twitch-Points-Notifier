"""T2 regression tests: profile switch journal, rollback and read-only lookups."""
import base64
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.infrastructure.storage import Storage
from app.services import miner, profiles


CONFIG_ALPHA = (
    b"import twitch_miner\nfrom twitch_miner import Streamer\n"
    b"twitch_miner.mine([Streamer('alpha')])\n"
)


def seed(filename):
    storage = Storage(filename)
    with storage.tx() as c:
        c.execute(
            "INSERT INTO channels(id,login,balance,alerts) VALUES('1','alpha',500,1)"
        )
    return storage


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
def failing_commit_db():
    cm = _real_write_db()
    c, storage = cm.__enter__()
    try:
        yield c, storage
    except BaseException:
        cm.__exit__(*sys.exc_info())
        raise
    else:
        exc = sqlite3.OperationalError('simulated commit failure')
        cm.__exit__(type(exc), exc, None)
        raise AssertionError('commit failure must be converted to Problem')


class ProfileFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.config_path = os.path.join(self.tmp.name, 'run.py')
        self.journal = os.path.join(self.tmp.name, '.channel-profiles-recovery.json')
        with open(self.config_path, 'wb') as f:
            f.write(CONFIG_ALPHA)
        seed(self.db)
        self.patchers = [
            mock.patch.object(miner, 'DB', self.db),
            mock.patch.object(miner, 'CONFIG', self.config_path),
            mock.patch.object(profiles, 'JOURNAL', self.journal),
            mock.patch.object(
                profiles, 'LOCKFILE', os.path.join(self.tmp.name, '.channel-profiles.lock')
            ),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def read_config(self):
        with open(self.config_path, 'rb') as f:
            return f.read()

    def prepare_two_profiles(self):
        self.assertEqual(
            profiles.list_profiles(),
            {'active': 1, 'profiles': [{'id': 1, 'name': 'Основной'}]},
        )
        self.assertEqual(profiles.create('Alt'), {'id': 2, 'name': 'Alt'})


class ProfileSwitchTests(ProfileFixture):
    def test_switch_success_changes_file_inode_context_and_clears_journal(self):
        self.prepare_two_profiles()
        inode = os.stat(self.config_path).st_ino
        journal_seen = []
        original_write = miner.write_inplace

        def checked_write(f, old, new):
            journal_seen.append(os.path.exists(self.journal))
            return original_write(f, old, new)

        with mock.patch.object(miner, 'write_inplace', side_effect=checked_write):
            result = profiles.switch(2)
        self.assertEqual(result, {'ok': True, 'active': 2, 'restart_required': True})
        self.assertEqual(journal_seen, [True])
        self.assertFalse(os.path.exists(self.journal))
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(self.read_config(), CONFIG_ALPHA.replace(
            b"[Streamer('alpha')]", b'[]'
        ))
        self.assertEqual(profiles.active_id(), 2)
        with Storage.open_read(self.db) as c:
            self.assertEqual(
                c.execute("SELECT login,list FROM watchlist_names").fetchall(), []
            )

    def test_switch_restores_old_file_on_db_failure(self):
        self.prepare_two_profiles()
        inode = os.stat(self.config_path).st_ino
        with mock.patch.object(
            miner, 'write_db', new=failing_commit_db
        ):
            with self.assertRaises(miner.Problem) as ctx:
                profiles.switch(2)
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (503, cfg.ERR_DB_ERROR))
        self.assertEqual(self.read_config(), CONFIG_ALPHA)
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(profiles.active_id(), 1)
        self.assertFalse(os.path.exists(self.journal))
        with Storage.open_read(self.db) as c:
            self.assertEqual(
                [tuple(r) for r in c.execute(
                    "SELECT login,list FROM watchlist_names"
                )], [('alpha', 'white')]
            )

    def test_switch_keeps_journal_when_restore_unverified(self):
        self.prepare_two_profiles()
        inode = os.stat(self.config_path).st_ino
        with mock.patch.object(
            miner, '_rewrite', side_effect=OSError('disk full')
        ):
            with self.assertRaises(miner.Problem) as ctx:
                profiles.switch(2)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.msg, cfg.ERR_FILE_ROLLBACK_FAILED)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertTrue(os.path.exists(self.journal))
        self.assertEqual(self.read_config(), CONFIG_ALPHA)
        self.assertEqual(os.stat(self.config_path).st_ino, inode)
        self.assertEqual(profiles.active_id(), 1)
        # Recovery restores/verifies the original bytes and removes the journal.
        profiles.recover()
        self.assertFalse(os.path.exists(self.journal))
        self.assertEqual(self.read_config(), CONFIG_ALPHA)

    def test_switch_clears_journal_only_after_restore_verification(self):
        self.prepare_two_profiles()
        events = []
        original_restore = miner.restore_inplace
        original_clear = profiles._clear_journal

        def restore(f, data, original):
            events.append(('restore-start', os.path.exists(self.journal)))
            original_restore(f, data, original)
            events.append(('restore-verified', os.path.exists(self.journal)))

        def clear():
            events.append(('clear', os.path.exists(self.journal)))
            original_clear()

        with mock.patch.object(
            miner, 'write_db', new=failing_commit_db
        ), mock.patch.object(
            miner, 'restore_inplace', side_effect=restore
        ), mock.patch.object(
            profiles, '_clear_journal', side_effect=clear
        ):
            with self.assertRaises(miner.Problem):
                profiles.switch(2)
        self.assertEqual(events, [
            ('restore-start', True),
            ('restore-verified', True),
            ('clear', True),
        ])
        self.assertFalse(os.path.exists(self.journal))
        self.assertEqual(self.read_config(), CONFIG_ALPHA)


class SnapshotValidationTests(ProfileFixture):
    @staticmethod
    def snapshot(**overrides):
        snap = {
            'version': 1,
            'miner_list_b64': base64.b64encode(
                b"[Streamer('alpha')]"
            ).decode('ascii'),
            'miner_logins': ['alpha'],
            'lists': [{
                'login': 'alpha', 'list': 'white',
                'added_at': '2026-01-01T00:00:00+00:00', 'seq': 1,
            }],
            'channels': [{
                'id': '1', 'login': 'alpha', 'alerts': True,
                'modes': {
                    'retention': 'inherit',
                    'aggregate_shortage': 'no',
                    'online_only': 'yes',
                },
                'watches': ['reward-1'],
            }],
        }
        snap.update(overrides)
        return snap

    def test_valid_snapshot_is_normalized(self):
        result = profiles._validate_snapshot(self.snapshot())
        self.assertEqual(result['miner_logins'], ['alpha'])
        self.assertEqual(result['lists'][0]['login'], 'alpha')

    def test_invalid_base64_and_miner_logins_mismatch_are_rejected(self):
        bad = [
            self.snapshot(miner_list_b64='not valid base64!!'),
            self.snapshot(miner_list_b64='YWJj'),  # decodes to non-Python bytes
            self.snapshot(miner_list_b64=base64.b64encode(
                b"Streamer('alpha')"
            ).decode('ascii')),  # not a list
            self.snapshot(miner_logins=['beta']),
            self.snapshot(miner_logins=['alpha', 'ALPHA']),
        ]
        for snap in bad:
            with self.subTest(snap=snap):
                with self.assertRaises(ValueError):
                    profiles._validate_snapshot(snap)

    def test_switch_rejects_corrupt_snapshot_before_any_mutation(self):
        self.prepare_two_profiles()
        corrupt = self.snapshot(miner_logins=['beta'])
        with Storage.open_tx(self.db) as c:
            c.execute(
                'UPDATE channel_profiles SET snapshot=? WHERE id=?',
                (json.dumps(corrupt), 2),
            )
        with self.assertRaises(miner.Problem) as ctx:
            profiles.switch(2)
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (409, cfg.PROFILE_CORRUPTED))
        self.assertEqual(self.read_config(), CONFIG_ALPHA)
        self.assertEqual(profiles.active_id(), 1)
        self.assertFalse(os.path.exists(self.journal))
        with Storage.open_read(self.db) as c:
            self.assertEqual(
                c.execute(
                    "SELECT list FROM watchlist_names WHERE login='alpha'"
                ).fetchone()['list'],
                'white',
            )


class ProfileReadOnlyTests(ProfileFixture):
    def test_profiles_use_read_only_active_queries(self):
        with Storage.open_tx(self.db) as c:
            Storage.put(c, 'channel_profile_active', '7')
            Storage.put(c, 'channel_profile_date_migration_open', '0')
        with mock.patch.object(
            miner, 'write_db', side_effect=AssertionError('must not write')
        ):
            self.assertEqual(profiles.active_id(), 7)
            self.assertFalse(profiles.dates_migration_open())
        with mock.patch.object(
            miner, 'write_db', side_effect=AssertionError('must not write')
        ), mock.patch.object(
            miner, 'DB', os.path.join(self.tmp.name, 'absent.sqlite3')
        ):
            self.assertIsNone(profiles.active_id())
            self.assertTrue(profiles.dates_migration_open())

    def test_reconcile_delegates_to_shared_miner_helper(self):
        with mock.patch.object(
            miner, 'apply_miner_config_state',
            wraps=miner.apply_miner_config_state,
        ) as shared:
            with Storage.open_tx(self.db) as c:
                profiles._reconcile(c, CONFIG_ALPHA)
        shared.assert_called_once()
        self.assertEqual(miner.lists_get()['white'], ['alpha'])


if __name__ == '__main__':
    unittest.main()
