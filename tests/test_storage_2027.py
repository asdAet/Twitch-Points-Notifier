"""Storage schema ownership, migrations and connection contracts (stdlib only)."""
import os
import sqlite3
import tempfile
import unittest

from app import config as cfg
from app.infrastructure import storage as storage_module
from app.infrastructure.storage import SCHEMA_VERSION, Storage


EXPECTED_TABLES = {
    'settings', 'channels', 'rewards', 'watches', 'outbox',
    'channel_online', 'watchlist_operations', 'channel_profiles',
    'watchlist_names', 'watchlist_white_sequence', 'watchlist_white_order',
    'miner_config_state',
}
EXPECTED_TRIGGERS = {
    'twh_white_order_insert', 'twh_white_order_to_white',
    'twh_white_order_from_white', 'twh_white_order_delete',
}


class StorageConnectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'bot.sqlite3')

    def test_new_db_has_all_tables_triggers_and_version(self):
        Storage(self.path)
        with Storage.open_read(self.path) as c:
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )}
            self.assertTrue(EXPECTED_TABLES <= tables, EXPECTED_TABLES - tables)
            triggers = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )}
            self.assertEqual(triggers, EXPECTED_TRIGGERS)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(
                c.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal'
            )
            columns = {r[1] for r in c.execute('PRAGMA table_info(watchlist_names)')}
            self.assertEqual(columns, {'login', 'list'})

    def test_legacy_db_migrates_idempotently(self):
        c = sqlite3.connect(self.path)
        try:
            c.executescript('''
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE channels (id TEXT PRIMARY KEY, login TEXT NOT NULL COLLATE NOCASE, balance INTEGER, balance_at TEXT, rewards_at TEXT, alerts INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE rewards (channel_id TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, cost INTEGER NOT NULL, enabled INTEGER NOT NULL, present INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(channel_id,id));
                CREATE TABLE watches (channel_id TEXT NOT NULL, reward_id TEXT NOT NULL, fired INTEGER NOT NULL DEFAULT 0, watch_token TEXT, PRIMARY KEY(channel_id,reward_id));
                CREATE TABLE outbox (id INTEGER PRIMARY KEY, channel_id TEXT NOT NULL, reward_id TEXT NOT NULL, message TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE channel_online (login TEXT PRIMARY KEY COLLATE NOCASE, state TEXT NOT NULL, observed_at TEXT);
                CREATE TABLE watchlist_operations (id TEXT PRIMARY KEY, login TEXT NOT NULL, list TEXT NOT NULL);
                CREATE TABLE watchlist_names (login TEXT PRIMARY KEY COLLATE NOCASE, list TEXT NOT NULL CHECK(list IN ('white','black')));
                INSERT INTO settings VALUES ('source_status','ok');
                INSERT INTO channels(id,login,alerts) VALUES ('1','alpha',1);
                INSERT INTO watches(channel_id,reward_id,watch_token) VALUES ('1','r',NULL);
                INSERT INTO outbox(channel_id,reward_id,message) VALUES ('1','r','hello');
                INSERT INTO watchlist_names(login,list) VALUES ('alpha','white'),('beta','black');
            ''')
            c.commit()
        finally:
            c.close()

        Storage(self.path)
        Storage(self.path)

        with Storage.open_read(self.path) as c:
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )}
            self.assertTrue(EXPECTED_TABLES <= tables)
            triggers = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )}
            self.assertEqual(triggers, EXPECTED_TRIGGERS)
            rows = dict(c.execute('SELECT login,list FROM watchlist_names'))
            self.assertEqual(rows, {'alpha': 'white', 'beta': 'black'})
            for table, column in (
                ('watches', 'state_initialized'), ('rewards', 'in_stock'),
                ('outbox', 'event_token'), ('channel_online', 'collected_at'),
                ('watchlist_operations', 'created_at'),
            ):
                cols = {r[1] for r in c.execute('PRAGMA table_info(' + table + ')')}
                self.assertIn(column, cols, table + '.' + column)
            self.assertIsNotNone(c.execute(
                'SELECT watch_token FROM watches WHERE channel_id=?', ('1',)
            ).fetchone()[0])
            self.assertIsNotNone(c.execute('SELECT event_token FROM outbox').fetchone()[0])
            self.assertEqual(c.execute(
                'SELECT watch_token FROM outbox'
            ).fetchone()[0], c.execute(
                'SELECT watch_token FROM watches'
            ).fetchone()[0])
        with Storage.open_read(self.path) as c:
            self.assertIsNotNone(c.execute(
                "SELECT added_at FROM watchlist_white_order WHERE login='alpha'"
            ).fetchone())
            self.assertEqual(
                [tuple(r) for r in c.execute(
                    'SELECT login,seq FROM watchlist_white_order'
                )],
                [('alpha', 1)],
            )
            self.assertEqual(c.execute(
                'SELECT value FROM watchlist_white_sequence WHERE id=1'
            ).fetchone()[0], 1)
        with Storage.open_tx(self.path) as c:
            c.execute("INSERT INTO watchlist_names(login,list) VALUES('gamma','none')")
            self.assertEqual(c.execute(
                'SELECT value FROM watchlist_white_sequence WHERE id=1'
            ).fetchone()[0], 1)
            c.execute("INSERT INTO watchlist_names(login,list) VALUES('delta','white')")
            self.assertEqual(c.execute(
                'SELECT value FROM watchlist_white_sequence WHERE id=1'
            ).fetchone()[0], 2)
            self.assertEqual(c.execute(
                'SELECT login FROM watchlist_white_order WHERE login=?', ('delta',)
            ).fetchone()[0], 'delta')

    def test_legacy_white_order_is_backfilled_and_stale_rows_removed(self):
        c = sqlite3.connect(self.path)
        try:
            c.executescript('''
                CREATE TABLE watchlist_names (login TEXT PRIMARY KEY COLLATE NOCASE, list TEXT NOT NULL CHECK(list IN ('white','black','none')));
                CREATE TABLE watchlist_white_sequence (id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL);
                CREATE TABLE watchlist_white_order (login TEXT PRIMARY KEY COLLATE NOCASE, added_at TEXT NOT NULL, seq INTEGER NOT NULL UNIQUE);
                INSERT INTO watchlist_names(login,list) VALUES ('alpha','white'),('beta','black'),('gamma','white');
                INSERT INTO watchlist_white_sequence(id,value) VALUES (1,5);
                INSERT INTO watchlist_white_order(login,added_at,seq) VALUES
                    ('beta','2024-01-01T00:00:00.000Z',5),
                    ('gamma','2024-02-02T00:00:00.000Z',4);
            ''')
            c.commit()
        finally:
            c.close()

        Storage(self.path)
        Storage(self.path)

        with Storage.open_read(self.path) as c:
            rows = [tuple(r) for r in c.execute(
                'SELECT login,seq FROM watchlist_white_order ORDER BY login'
            )]
            self.assertEqual(rows, [('alpha', 6), ('gamma', 4)])
            self.assertIsNotNone(c.execute(
                "SELECT added_at FROM watchlist_white_order WHERE login='alpha'"
            ).fetchone()[0])
            self.assertEqual(c.execute(
                'SELECT value FROM watchlist_white_sequence WHERE id=1'
            ).fetchone()[0], 6)

    def test_newer_version_fails_explicitly(self):
        c = sqlite3.connect(self.path)
        try:
            c.execute('PRAGMA user_version = 2')
            c.commit()
        finally:
            c.close()
        with self.assertRaises(RuntimeError) as ctx:
            Storage(self.path)
        self.assertIn('2', str(ctx.exception))

    def test_open_read_is_readonly_and_does_not_create(self):
        Storage(self.path)
        with Storage.open_read(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM settings').fetchone()[0], 0)
            with self.assertRaises(sqlite3.OperationalError):
                c.execute("INSERT INTO settings VALUES ('x','y')")
        missing = os.path.join(self.tmp.name, 'missing.sqlite3')
        with self.assertRaises(sqlite3.OperationalError):
            with Storage.open_read(missing) as c:
                c.execute('SELECT 1')
        self.assertFalse(os.path.exists(missing))

    def test_tx_commits_and_rolls_back(self):
        st = Storage(self.path)
        with st.tx() as c:
            self.assertTrue(c.in_transaction)
            c.execute("INSERT INTO settings VALUES ('a','1')")
        with st.read() as c:
            self.assertEqual(c.execute("SELECT value FROM settings WHERE key='a'").fetchone()[0], '1')

        with self.assertRaises(ValueError):
            with st.tx() as c:
                c.execute("INSERT INTO settings VALUES ('b','2')")
                raise ValueError('boom')
        with st.read() as c:
            self.assertIsNone(c.execute("SELECT value FROM settings WHERE key='b'").fetchone())

        with st.db() as c:
            self.assertTrue(c.in_transaction)
            c.execute("INSERT INTO settings VALUES ('c','3')")
        with st.read() as c:
            self.assertEqual(c.execute("SELECT value FROM settings WHERE key='c'").fetchone()[0], '3')

    def test_read_works_while_writer_holds_immediate_tx(self):
        st = Storage(self.path)
        with st.tx() as writer:
            writer.execute("INSERT INTO settings VALUES ('a','1')")
            with st.read() as reader:
                self.assertIsNone(reader.execute(
                    "SELECT value FROM settings WHERE key='a'"
                ).fetchone())
        with st.read() as reader:
            self.assertEqual(reader.execute(
                "SELECT value FROM settings WHERE key='a'"
            ).fetchone()[0], '1')


if __name__ == '__main__':
    unittest.main()
