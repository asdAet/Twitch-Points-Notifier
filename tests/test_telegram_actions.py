"""Stdlib-only tests for the Telegram use-case service and async adapter."""
import contextlib
import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.infrastructure.storage import Storage
from app.services import miner, profiles, telegram_actions as actions
from tests import support


class TelegramTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.config_path = os.path.join(self.tmp.name, 'run.py')
        with open(self.config_path, 'wb') as f:
            f.write(
                b"import twitch_miner\n"
                b"from twitch_miner import Streamer, StreamerSettings\n"
                b"twitch_miner.mine([Streamer('alpha', "
                b"settings=StreamerSettings(make_predictions=False))])\n"
            )
        self.patches = [
            mock.patch.object(miner, 'DB', self.db_path),
            mock.patch.object(miner, 'CONFIG', self.config_path),
            mock.patch.object(
                profiles, 'LOCKFILE',
                os.path.join(self.tmp.name, '.channel-profiles.lock'),
            ),
            mock.patch.object(
                profiles, 'JOURNAL',
                os.path.join(self.tmp.name, '.channel-profiles-recovery.json'),
            ),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.storage = Storage(self.db_path)

    def seed(self, channel_id, login, alerts=1, balance=None):
        with self.storage.tx() as c:
            c.execute(
                'INSERT INTO channels(id,login,alerts,balance) VALUES(?,?,?,?)',
                (channel_id, login, alerts, balance),
            )
            row = c.execute(
                'SELECT rowid FROM channels WHERE id=?', (channel_id,)
            ).fetchone()
            return row['rowid']


class StaticContractTests(unittest.TestCase):
    def test_service_has_no_telegram_import_and_no_ddl(self):
        service = support.read_source('app/services/telegram_actions.py')
        main = support.read_source('app/interfaces/telegram/main.py')
        self.assertNotRegex(service, r'\b(?:from|import)\s+telegram\b')
        self.assertNotRegex(
            service,
            r'\b(?:CREATE|ALTER|DROP)\s+(?:TABLE|TRIGGER|INDEX)\b',
        )
        self.assertNotRegex(
            main,
            r'\b(?:SELECT|INSERT|UPDATE|DELETE)\b',
            'main.py must not contain raw SQL statements',
        )
        for forbidden in ('_serialized', 'fcntl.flock', 'db.tx(', 'db.db('):
            self.assertNotIn(forbidden, main)
        self.assertIn('asyncio.to_thread(', main)
        self.assertIn("actions.render", main)

    def test_error_handler_contract_preserved(self):
        source = support.read_source('app/interfaces/telegram/main.py')
        handler = re.search(
            r'async def error_handler\(update, context\):(.*?)\n\n',
            source, re.S,
        )
        self.assertIsNotNone(handler)
        body = handler.group(1)
        for expected in (
            'logging.error(cfg.LOG_TELEGRAM_HANDLER_ERROR,exc_info=error)',
            'ui.error_report(error)',
            'ui.message_fits(text)',
            'reply_document',
        ):
            self.assertIn(expected, body)
        self.assertNotIn('GENERIC_ERROR_REASON_MAX', body)


class RenderReadTests(TelegramTestCase):
    def test_render_reads_without_writes(self):
        alpha = self.seed('c1', 'alpha', alerts=1, balance=100)
        beta = self.seed('c2', 'beta', alerts=0, balance=50)
        with self.storage.tx() as c:
            Storage.put(c, 'channels_page', '1')
        config = [
            {'login': 'alpha', 'settings': {}},
            {'login': 'beta', 'settings': {}},
        ]
        with mock.patch.object(miner, 'config', return_value=config), \
                mock.patch.object(actions, 'PAGE', 1), \
                mock.patch.object(
                    Storage, 'tx',
                    side_effect=AssertionError('render must not write'),
                ), mock.patch.object(
                    Storage, 'open_tx',
                    side_effect=AssertionError('render must not write'),
                ):
            home_text, _home_rows = actions.render(self.storage, 'home:0')
            self.assertIn('alpha', home_text)
            self.assertIn('Каналов в майнере: 2', home_text)

            _text, rows = actions.render(self.storage, 'channels:last')
            callbacks = [
                button.callback_data for row in rows for button in row
            ]
            self.assertIn(f'channel:{beta}', callbacks)
            self.assertNotIn(f'channel:{alpha}', callbacks)

            with self.storage.read() as c:
                self.assertEqual(
                    Storage.get(c, 'channels_page'), '1',
                    'channels:last must not persist the page',
                )

    def test_invalid_stored_channels_page_falls_back_to_first_page(self):
        alpha = self.seed('c1', 'alpha', alerts=1, balance=100)
        self.seed('c2', 'beta', alerts=0, balance=50)
        with self.storage.tx() as c:
            Storage.put(c, 'channels_page', 'broken')
        config = [
            {'login': 'alpha', 'settings': {}},
            {'login': 'beta', 'settings': {}},
        ]
        with mock.patch.object(miner, 'config', return_value=config), \
                mock.patch.object(actions, 'PAGE', 1):
            _text, rows = actions.render(self.storage, 'channels:last')
        callbacks = [button.callback_data for row in rows for button in row]
        self.assertIn(f'channel:{alpha}', callbacks)


class ProfileViewTests(TelegramTestCase):
    def test_profile_view_takes_lock_and_recover(self):
        events = []
        state = {
            'active': 1,
            'profiles': [{'id': 1, 'name': 'Основной'}],
        }

        @contextlib.contextmanager
        def fake_lock():
            events.append('lock')
            yield
            events.append('unlock')

        with mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(
                    profiles, 'recover', side_effect=lambda: events.append('recover')
                ), mock.patch.object(
                    profiles, 'list_profiles',
                    side_effect=lambda: (events.append('list'), state)[1],
                ):
            text, rows = actions.render(self.storage, 'profiles:0')
        self.assertEqual(events, ['lock', 'recover', 'list', 'unlock'])
        labels = [button.text for row in rows for button in row]
        self.assertTrue(any('Основной' in label for label in labels))
        self.assertTrue(rows)

        events.clear()
        with mock.patch.object(
            profiles, 'lock', side_effect=AssertionError('home must not lock')
        ), mock.patch.object(miner, 'config', return_value=[]):
            actions.render(self.storage, 'home:0')


class MutationTransactionTests(TelegramTestCase):
    def _spies(self):
        events = []
        real_tx = Storage.tx

        @contextlib.contextmanager
        def fake_lock():
            events.append('lock')
            yield

        @contextlib.contextmanager
        def fake_tx(storage_self):
            events.append('tx')
            with real_tx(storage_self) as c:
                yield c

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(profiles, 'lock', fake_lock))
        stack.enter_context(mock.patch.object(
            profiles, 'recover', side_effect=lambda: events.append('recover')
        ))
        stack.enter_context(mock.patch.object(Storage, 'tx', fake_tx))
        self.addCleanup(stack.close)
        return events, stack

    def assert_one_tx(self, events, call):
        events.clear()
        result = call()
        self.assertEqual(events[:3], ['lock', 'recover', 'tx'], events)
        self.assertEqual(events.count('tx'), 1, events)
        self.assertEqual(events.count('lock'), 1, events)
        self.assertEqual(events.count('recover'), 1, events)
        return result

    def test_mutations_use_one_tx_and_profile_lock_order(self):
        events, _stack = self._spies()
        row = self.seed('c1', 'alpha', alerts=1, balance=10)
        with self.storage.tx() as c:
            c.execute(
                "INSERT INTO rewards(channel_id,id,title,cost,enabled) "
                "VALUES('c1','r1','Reward',5,1)"
            )
            reward_row = c.execute(
                "SELECT rowid FROM rewards WHERE channel_id='c1' AND id='r1'"
            ).fetchone()['rowid']

        self.assert_one_tx(
            events,
            lambda: actions.toggle_global_setting(
                self.storage, 'retention_global'
            ),
        )
        self.assert_one_tx(
            events,
            lambda: actions.set_channel_mode_by_row(
                self.storage, row, 'retention', 'yes'
            ),
        )
        self.assert_one_tx(
            events,
            lambda: actions.toggle_channel_alerts_by_row(self.storage, row),
        )
        self.assert_one_tx(
            events,
            lambda: actions.toggle_channel_alerts_by_row(self.storage, row),
        )
        self.assert_one_tx(
            events,
            lambda: actions.clear_channel_watches_by_row(self.storage, row),
        )
        self.assert_one_tx(
            events,
            lambda: actions.toggle_reward_by_row(
                self.storage, reward_row, 0
            ),
        )
        self.assert_one_tx(
            events,
            lambda: actions.toggle_reward_by_row(
                self.storage, reward_row, 0
            ),
        )
        self.assert_one_tx(
            events,
            lambda: actions.set_interval(self.storage, 45),
        )
        seq, before = self.assert_one_tx(
            events,
            lambda: actions.request_refresh(self.storage),
        )
        self.assertIsInstance(seq, int)
        self.assertIsInstance(before, int)

        entries = [{
            'name': 'miner.log.2026-12-24', 'dev': 1, 'ino': 2,
            'mtime': 3, 'size': 4,
        }]
        with self.storage.tx() as c:
            Storage.put(c, 'archive_entries', json.dumps(entries))
        self.assert_one_tx(
            events,
            lambda: actions.prepare_archive_confirmation(self.storage),
        )
        with self.storage.read() as c:
            token = json.loads(
                Storage.get(c, 'archive_confirmation')
            )['token']
            self.assertTrue(token)
        notice = self.assert_one_tx(
            events,
            lambda: actions.confirm_archive_delete(self.storage, token),
        )
        self.assertEqual(notice, '')
        with self.storage.tx() as c:
            self.assertEqual(Storage.get(c, 'delete_requested'), '1')
            payload = json.loads(Storage.get(c, 'archive_delete_payload'))
        self.assertEqual(payload, entries)

        # Invalid confirmation clears state in the same single transaction.
        with self.storage.tx() as c:
            Storage.put(c, 'archive_confirmation', json.dumps({
                'token': 'stale',
                'expires': time.time() - 1,
                'entries': entries,
            }))
        notice = self.assert_one_tx(
            events,
            lambda: actions.confirm_archive_delete(self.storage, 'bad'),
        )
        self.assertEqual(notice, cfg.CONFIRMATION_EXPIRED)
        with self.storage.read() as c:
            self.assertEqual(Storage.get(c, 'archive_confirmation'), '')

    def test_restart_miner_runs_docker_without_profile_lock_or_recovery(self):
        calls = []
        with mock.patch.object(
            profiles, 'lock',
            side_effect=AssertionError('restart must not take the profile lock'),
        ), mock.patch.object(
            profiles, 'recover',
            side_effect=AssertionError('restart must not recover profiles'),
        ), mock.patch.object(
            miner, 'docker',
            side_effect=lambda *args: calls.append(args) or '',
        ):
            actions.restart_miner(self.storage)
        self.assertEqual(calls, [('restart', '--time', '20', miner.MINER)])

    def test_profile_and_miner_mutations_order_lock_recover_before_rules(self):
        events = []
        calls = []

        @contextlib.contextmanager
        def fake_lock():
            events.append('lock')
            yield

        with mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(
                    profiles, 'recover',
                    side_effect=lambda: events.append('recover'),
                ):
            def mark(name, result=None):
                def call(*args, **kwargs):
                    events.append(name)
                    calls.append((name, args, kwargs))
                    return result
                return call

            with mock.patch.object(
                profiles, 'switch', side_effect=mark(
                    'switch', {'ok': True, 'active': 2, 'restart_required': True}
                )
            ), mock.patch.object(
                profiles, 'create', side_effect=mark('create', {'id': 2})
            ), mock.patch.object(
                profiles, 'rename', side_effect=mark('rename', {'ok': True})
            ), mock.patch.object(
                profiles, 'delete', side_effect=mark('delete', {'ok': True})
            ), mock.patch.object(
                miner, 'config', side_effect=mark(
                    'config', [{'login': 'alpha', 'settings': {
                        'watch_streak': False,
                    }}]
                )
            ), mock.patch.object(
                miner, 'docker', side_effect=mark('docker', '')
            ), mock.patch.object(
                miner, 'lists_put', side_effect=mark('lists_put')
            ):
                funcs = [
                    lambda: actions.profile_switch(self.storage, 2),
                    lambda: actions.profile_create(self.storage, 'New'),
                    lambda: actions.profile_rename(self.storage, 2, 'New2'),
                    lambda: actions.profile_delete(self.storage, 2),
                    lambda: actions.add_miner_channel(self.storage, 'beta'),
                    lambda: actions.rename_miner_channel(
                        self.storage, 'alpha', 'beta'
                    ),
                    lambda: actions.delete_miner_channel(self.storage, 'alpha'),
                    lambda: actions.toggle_miner_setting(
                        self.storage, 'alpha', 'watch_streak'
                    ),
                    lambda: actions.move_list_entry(
                        self.storage, 'alpha', 'black'
                    ),
                    lambda: actions.delete_list_entry(self.storage, 'alpha'),
                ]
                for func in funcs:
                    events.clear()
                    func()
                    self.assertEqual(
                        events[:3], ['lock', 'recover', events[2]], events
                    )
                    self.assertNotIn('lock', events[3:])
            # One lock/recover for a multi-name list add; each name uses miner.
            with mock.patch.object(
                miner, 'lists_put', side_effect=mark('lists_put')
            ):
                events.clear()
                actions.add_list_entries(
                    self.storage, 'white', ['one', 'two']
                )
            self.assertEqual(events, ['lock', 'recover', 'lists_put', 'lists_put'])


class ProfileViewLockTests(TelegramTestCase):
    def test_profile_view_uses_lock_and_render_does_not_write(self):
        events = []
        state = {
            'active': 1,
            'profiles': [{'id': 1, 'name': 'Основной'}],
        }

        @contextlib.contextmanager
        def fake_lock():
            events.append('lock')
            yield

        with mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(
                    profiles, 'recover',
                    side_effect=lambda: events.append('recover'),
                ), mock.patch.object(
                    profiles, 'list_profiles', side_effect=lambda: state
                ):
            actions.render(self.storage, 'profiles:0')
        self.assertEqual(events[:2], ['lock', 'recover'])


class RefreshPollTests(TelegramTestCase):
    def test_source_status_uses_shared_heartbeat_freshness(self):
        now = time.time()
        with self.storage.tx() as c:
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'interval', '2')
            Storage.put(c, 'heartbeat', str(now))
        with self.storage.read() as c:
            self.assertEqual(actions.source_status(c), 'ok')
        with self.storage.tx() as c:
            Storage.put(c, 'heartbeat', str(now + 300))
        with self.storage.read() as c:
            self.assertEqual(actions.source_status(c), cfg.COLLECTOR_STALE)
        with self.storage.tx() as c:
            Storage.put(c, 'heartbeat', str(now - 300))
        with self.storage.read() as c:
            self.assertEqual(actions.source_status(c), cfg.COLLECTOR_STALE)
        with self.storage.tx() as c:
            Storage.put(c, 'heartbeat', 'nan')
        with self.storage.read() as c:
            self.assertEqual(
                actions.source_status(c), cfg.COLLECTOR_STATUS_ERROR
            )

    def test_refresh_poll_reads_status_without_lock(self):
        with self.storage.tx() as c:
            Storage.put(c, 'scan_seq', '5')
            Storage.put(c, 'total_events', '9')
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'caught_up', '1')
        with mock.patch.object(
            profiles, 'lock', side_effect=AssertionError('poll must not lock')
        ), mock.patch.object(
            Storage, 'open_tx',
            side_effect=AssertionError('poll must stay read-only'),
        ):
            result = actions.refresh_status(self.storage, 4, 2)
        self.assertEqual(result, cfg.REFRESH_DONE_NEW.format(count=7))

        with self.storage.tx() as c:
            Storage.put(c, 'source_status', 'error')
        with mock.patch.object(profiles, 'lock', side_effect=AssertionError()):
            self.assertEqual(
                actions.refresh_status(self.storage, 4, 2),
                cfg.REFRESH_READ_ERROR,
            )
        with mock.patch.object(profiles, 'lock', side_effect=AssertionError()):
            self.assertIsNone(actions.refresh_status(self.storage, 5, 2))


class NotificationTests(TelegramTestCase):
    def test_notifications_claim_and_confirm_use_storage_tx(self):
        with self.storage.tx() as c:
            for index in range(2):
                c.execute(
                    "INSERT INTO outbox(channel_id,reward_id,message,event_token,kind) "
                    "VALUES('c1','r1',?,'evt'||?,'ready')",
                    (f'message {index}', index),
                )
        events = []
        real_tx = Storage.tx

        @contextlib.contextmanager
        def spy_tx(storage_self):
            events.append('tx')
            with real_tx(storage_self) as c:
                yield c

        with mock.patch.object(
            profiles, 'lock', side_effect=AssertionError('notifications must not lock')
        ), mock.patch.object(Storage, 'evaluate'), \
                mock.patch.object(Storage, 'tx', spy_tx):
            item = actions.claim_notification(self.storage, 1000.0, 120)
            self.assertIsNotNone(item)
            self.assertEqual(events, ['tx'])
            self.assertEqual(
                actions.release_notification(self.storage, item), 1
            )
            self.assertEqual(events, ['tx', 'tx'])
            claimed = actions.claim_notification(self.storage, 1000.0, 120)
            self.assertEqual(
                actions.confirm_notification(self.storage, claimed), True
            )
            remaining = actions.claim_notification(self.storage, 1000.0, 120)
            self.assertIsNotNone(remaining)
        self.assertEqual(events, ['tx'] * 5)


class ArchiveConfirmationTests(TelegramTestCase):
    def test_archive_confirmation_rules_reused(self):
        events = []
        real_tx = Storage.tx

        @contextlib.contextmanager
        def fake_lock():
            events.append('lock')
            yield

        @contextlib.contextmanager
        def spy_tx(storage_self):
            events.append('tx')
            with real_tx(storage_self) as c:
                yield c

        entries = [{
            'name': 'miner.log.2026-12-24', 'dev': 1, 'ino': 2,
            'mtime': 3, 'size': 1024,
        }]
        with self.storage.tx() as c:
            Storage.put(c, 'archive_entries', json.dumps(entries))
        with mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(
                    profiles, 'recover',
                    side_effect=lambda: events.append('recover'),
                ), mock.patch.object(Storage, 'tx', spy_tx):
            actions.prepare_archive_confirmation(self.storage)
        self.assertEqual(events, ['lock', 'recover', 'tx'])
        with self.storage.read() as c:
            record = json.loads(Storage.get(c, 'archive_confirmation'))
            self.assertEqual(record['entries'], entries)
            self.assertGreaterEqual(
                record['expires'] - time.time(),
                cfg.ARCHIVE_CONFIRM_TTL_SECONDS - 5,
            )
            token = record['token']
        with mock.patch.object(profiles, 'lock', fake_lock), \
                mock.patch.object(profiles, 'recover'), \
                mock.patch.object(Storage, 'tx', spy_tx):
            notice = actions.confirm_archive_delete(self.storage, token)
        self.assertEqual(notice, '')
        with self.storage.read() as c:
            self.assertEqual(Storage.get(c, 'delete_requested'), '1')
            self.assertEqual(Storage.get(c, 'delete_result'), cfg.DELETE_REQUEST_SENT)
            self.assertEqual(Storage.get(c, 'archive_confirmation'), '')

    def test_api_and_telegram_share_one_confirmation_protocol(self):
        from app.services import archives as archive_service
        entries = [{
            'name': 'miner.log.2026-12-24', 'dev': 1, 'ino': 2,
            'mtime': 3, 'size': 1024,
        }]
        with self.storage.tx() as c:
            Storage.put(c, 'source_status', 'ok')
            Storage.put(c, 'archive_entries', json.dumps(entries))
        # Telegram prepares the shared record; HTTP consumes its token.
        actions.prepare_archive_confirmation(self.storage)
        with self.storage.read() as c:
            record = json.loads(Storage.get(c, archive_service.CONFIRMATION_KEY))
        result = archive_service.archives_delete({'token': record['token']})
        self.assertEqual(result, {'ok': True, 'status': 'queued', 'count': 1})
        with self.storage.read() as c:
            self.assertEqual(Storage.get(c, archive_service.CONFIRMATION_KEY), '')
            self.assertEqual(
                Storage.get(c, 'delete_result'), cfg.DELETE_REQUESTED_VIA_API
            )

        # HTTP prepares the exception record; Telegram confirms it.
        with self.storage.tx() as c:
            Storage.put(c, 'delete_requested', '0')
        prepared = archive_service.archives_prepare()
        notice = actions.confirm_archive_delete(
            self.storage, prepared['token']
        )
        self.assertEqual(notice, '')
        with self.storage.read() as c:
            self.assertEqual(Storage.get(c, 'delete_requested'), '1')
            self.assertEqual(Storage.get(c, 'delete_result'), cfg.DELETE_REQUEST_SENT)
            self.assertEqual(Storage.get(c, archive_service.CONFIRMATION_KEY), '')


if __name__ == '__main__':
    unittest.main()
