"""Contract tests for the settings service used by the miner facade."""
import os
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.domain.errors import Problem
from app.infrastructure.storage import Storage
from app.services import miner, settings


class SettingsServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'bot.sqlite3')
        storage = Storage(self.db)
        with storage.tx() as c:
            c.execute(
                "INSERT INTO channels(id,login,balance,alerts) "
                "VALUES('1','alpha',500,1)"
            )
            c.execute(
                "INSERT INTO rewards(channel_id,id,title,cost,enabled,present) "
                "VALUES('1','r1','Reward',5,1,1)"
            )
        patcher = mock.patch.object(miner, 'DB', self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_get_uses_read_db_only(self):
        boom = mock.Mock(side_effect=AssertionError('GET must not use write_db'))
        with mock.patch.object(miner, 'write_db', boom):
            values = settings.settings()
            options = settings.channel_options('alpha')
            self.assertIn('interval', values)
            self.assertEqual(options['login'], 'alpha')
        boom.assert_not_called()

    def test_settings_update_validates_and_persists(self):
        updated = settings.settings({
            'interval': 7,
            'reward_price_global': 'no',
        })
        self.assertEqual(updated['interval'], 7)
        self.assertEqual(updated['reward_price_global'], 'no')
        with self.assertRaises(Problem) as ctx:
            settings.settings({'reward_price_global': 'maybe'})
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.msg,
                         cfg.ERR_FLAG_MODE.format(key='reward_price_global'))

    def test_global_helpers_normalize_corrupt_values_and_toggle(self):
        with Storage.open_tx(self.db) as c:
            Storage.put(c, 'retention_global', 'corrupt')
            Storage.put(c, 'reward_price_global', 'no')
        with Storage.open_read(self.db) as c:
            flags = settings.global_flags(c)
            self.assertIs(flags['retention_global'], False)
            self.assertIs(flags['reward_price_global'], False)
            self.assertIs(flags['hide_default_rewards'], False)
            self.assertIs(
                settings.global_enabled(c, 'retention_global'), False
            )
        with Storage.open_tx(self.db) as c:
            self.assertEqual(
                settings.toggle_global_flag(
                    c, Storage, 'retention_global'
                ),
                'yes',
            )
            self.assertEqual(
                settings.toggle_global_flag(
                    c, Storage, 'reward_price_global'
                ),
                'yes',
            )
        with Storage.open_read(self.db) as c:
            self.assertEqual(Storage.get(c, 'retention_global'), 'yes')
            self.assertEqual(Storage.get(c, 'reward_price_global'), 'yes')
        with Storage.open_tx(self.db) as c:
            with self.assertRaises(ValueError):
                settings.global_enabled(c, 'unknown')
            with self.assertRaises(ValueError):
                settings.set_global_flag(
                    c, Storage, 'unknown', 'yes'
                )
            with self.assertRaises(ValueError):
                settings.set_global_flag(
                    c, Storage, 'retention_global', 'maybe'
                )

    def test_channel_options_update_and_validation(self):
        options = settings.channel_options('alpha', {
            'alerts': False, 'retention': 'yes',
        })
        self.assertFalse(options['alerts'])
        self.assertEqual(options['retention'], 'yes')
        self.assertTrue(options['retain_effective'])
        with self.assertRaises(Problem) as ctx:
            settings.channel_options('alpha', {'alerts': 1})
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (400, cfg.ERR_ALERTS_BOOL))

    def test_watches_update_and_clear_watches(self):
        self.assertEqual(
            settings.watches_update('alpha', 'r1', True),
            {'ok': True, 'enabled': True},
        )
        with self.assertRaises(Problem) as ctx:
            settings.watches_update('alpha', 'missing', True)
        self.assertEqual((ctx.exception.status, ctx.exception.msg),
                         (404, cfg.ERR_REWARD_MISSING))
        self.assertEqual(
            settings.clear_watches('alpha'), {'ok': True, 'removed': 1}
        )

    def test_refresh_requests_scan_and_returns_safe_scan_seq(self):
        before = time.time_ns()
        result = settings.refresh()
        self.assertEqual(result, {
            'ok': True, 'status': 'requested', 'scan_seq': 0,
        })
        with Storage.open_read(self.db) as c:
            self.assertGreaterEqual(
                int(Storage.get(c, 'refresh_request')), before
            )


if __name__ == '__main__':
    unittest.main()
