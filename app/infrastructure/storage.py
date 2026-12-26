"""Текущее состояние, настройки и очередь уведомлений; SQLite WAL."""
import json
import math
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from app import config as cfg
from app.domain import modes as domain_modes

SCHEMA_VERSION = 1

# All schema DDL in one place: Storage owns migrations and service modules
# never execute CREATE/ALTER/TRIGGER statements.
SCHEMA = (
    'CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS channels (id TEXT PRIMARY KEY, login TEXT NOT NULL COLLATE NOCASE, balance INTEGER, balance_at TEXT, rewards_at TEXT, alerts INTEGER NOT NULL DEFAULT 1)',
    'CREATE TABLE IF NOT EXISTS rewards (channel_id TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, cost INTEGER NOT NULL, enabled INTEGER NOT NULL, present INTEGER NOT NULL DEFAULT 1, paused INTEGER NOT NULL DEFAULT 0, in_stock INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(channel_id,id))',
    'CREATE TABLE IF NOT EXISTS watches (channel_id TEXT NOT NULL, reward_id TEXT NOT NULL, fired INTEGER NOT NULL DEFAULT 0, watch_token TEXT, state_initialized INTEGER NOT NULL DEFAULT 0, state_present INTEGER NOT NULL DEFAULT 0, state_enabled INTEGER NOT NULL DEFAULT 0, state_paused INTEGER NOT NULL DEFAULT 0, state_in_stock INTEGER NOT NULL DEFAULT 1, state_cost INTEGER, state_title TEXT, PRIMARY KEY(channel_id,reward_id))',
    'CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, channel_id TEXT NOT NULL, reward_id TEXT NOT NULL, message TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, kind TEXT NOT NULL DEFAULT \'ready\', delivery_state TEXT NOT NULL DEFAULT \'pending\', delivery_token TEXT, sending_since REAL)',
    'CREATE INDEX IF NOT EXISTS rewards_channel ON rewards(channel_id,present)',
    'CREATE TABLE IF NOT EXISTS channel_online (login TEXT PRIMARY KEY COLLATE NOCASE, state TEXT NOT NULL, observed_at TEXT, collected_at REAL)',
    'CREATE TABLE IF NOT EXISTS watchlist_operations (id TEXT PRIMARY KEY, login TEXT NOT NULL, list TEXT NOT NULL, created_at INTEGER)',
    'CREATE TABLE IF NOT EXISTS channel_profiles (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, snapshot TEXT NOT NULL)',
    "CREATE TABLE IF NOT EXISTS watchlist_names (login TEXT PRIMARY KEY COLLATE NOCASE, list TEXT NOT NULL CHECK(list IN ('white','black','none')))",
    'CREATE TABLE IF NOT EXISTS watchlist_white_sequence (id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL)',
    'CREATE TABLE IF NOT EXISTS watchlist_white_order (login TEXT PRIMARY KEY COLLATE NOCASE, added_at TEXT NOT NULL, seq INTEGER NOT NULL UNIQUE)',
    'CREATE TABLE IF NOT EXISTS miner_config_state (login TEXT PRIMARY KEY COLLATE NOCASE)',
    '''CREATE TRIGGER IF NOT EXISTS twh_white_order_insert AFTER INSERT ON watchlist_names
    WHEN NEW.list='white' BEGIN
      UPDATE watchlist_white_sequence SET value=value+1 WHERE id=1;
      INSERT INTO watchlist_white_order(login,added_at,seq)
      VALUES(NEW.login,strftime('%Y-%m-%dT%H:%M:%fZ','now'),(SELECT value FROM watchlist_white_sequence WHERE id=1))
      ON CONFLICT(login) DO UPDATE SET added_at=excluded.added_at,seq=excluded.seq;
    END''',
    '''CREATE TRIGGER IF NOT EXISTS twh_white_order_to_white AFTER UPDATE OF list ON watchlist_names
    WHEN NEW.list='white' AND OLD.list<>'white' BEGIN
      UPDATE watchlist_white_sequence SET value=value+1 WHERE id=1;
      INSERT INTO watchlist_white_order(login,added_at,seq)
      VALUES(NEW.login,strftime('%Y-%m-%dT%H:%M:%fZ','now'),(SELECT value FROM watchlist_white_sequence WHERE id=1))
      ON CONFLICT(login) DO UPDATE SET added_at=excluded.added_at,seq=excluded.seq;
    END''',
    '''CREATE TRIGGER IF NOT EXISTS twh_white_order_from_white AFTER UPDATE OF list ON watchlist_names
    WHEN NEW.list<>'white' AND OLD.list='white' BEGIN
      DELETE FROM watchlist_white_order WHERE login=NEW.login;
    END''',
    '''CREATE TRIGGER IF NOT EXISTS twh_white_order_delete AFTER DELETE ON watchlist_names BEGIN
      DELETE FROM watchlist_white_order WHERE login=OLD.login;
    END''',
)
AGGREGATE_REWARD_ID = '__aggregate__'
REWARD_NOTIFY_KEYS = {'reward_availability_global': 'availability', 'reward_price_global': 'price'}

LEGACY_COLUMNS = (
    ('watches', 'watch_token', 'TEXT'),
    ('watches', 'state_initialized', 'INTEGER NOT NULL DEFAULT 0'),
    ('watches', 'state_present', 'INTEGER NOT NULL DEFAULT 0'),
    ('watches', 'state_enabled', 'INTEGER NOT NULL DEFAULT 0'),
    ('watches', 'state_paused', 'INTEGER NOT NULL DEFAULT 0'),
    ('watches', 'state_in_stock', 'INTEGER NOT NULL DEFAULT 1'),
    ('watches', 'state_cost', 'INTEGER'),
    ('watches', 'state_title', 'TEXT'),
    ('rewards', 'paused', 'INTEGER NOT NULL DEFAULT 0'),
    ('rewards', 'in_stock', 'INTEGER NOT NULL DEFAULT 1'),
    ('outbox', 'watch_token', 'TEXT'),
    ('outbox', 'event_token', 'TEXT'),
    ('outbox', 'kind', "TEXT NOT NULL DEFAULT 'ready'"),
    ('outbox', 'delivery_state', "TEXT NOT NULL DEFAULT 'pending'"),
    ('outbox', 'delivery_token', 'TEXT'),
    ('outbox', 'sending_since', 'REAL'),
    ('channel_online', 'collected_at', 'REAL'),
    ('watchlist_operations', 'created_at', 'INTEGER'),
)


def _uri(path, mode):
    return Path(str(path)).absolute().as_uri() + '?mode=' + mode


class Storage:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def _migrate(self):
        c = sqlite3.connect(_uri(self.path, 'rwc'), uri=True, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute('PRAGMA journal_mode=WAL')
            version = c.execute('PRAGMA user_version').fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    'unsupported database schema version '
                    f'{version} (supported {SCHEMA_VERSION})'
                )
            c.execute('BEGIN IMMEDIATE')
            try:
                for statement in SCHEMA:
                    if not statement.startswith('CREATE TRIGGER'):
                        c.execute(statement)
                for table, column, ddl in LEGACY_COLUMNS:
                    columns = {
                        r['name'] for r in c.execute(
                            'PRAGMA table_info(' + table + ')'
                        )
                    }
                    if column not in columns:
                        c.execute(
                            'ALTER TABLE ' + table +
                            ' ADD COLUMN ' + column + ' ' + ddl
                        )

                # Upgrade the previously published two-list draft, preserving rows.
                row = c.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='watchlist_names'"
                ).fetchone()
                if row is not None and "'none'" not in row[0]:
                    columns = [
                        info[1]
                        for info in c.execute('PRAGMA table_info(watchlist_names)')
                    ]
                    if columns != ['login', 'list']:
                        raise RuntimeError('unsupported watchlist_names schema')
                    c.execute('ALTER TABLE watchlist_names RENAME TO watchlist_names_old')
                    c.execute(
                        "CREATE TABLE watchlist_names (login TEXT PRIMARY KEY COLLATE NOCASE, "
                        "list TEXT NOT NULL CHECK(list IN ('white','black','none')))"
                    )
                    c.execute('INSERT INTO watchlist_names SELECT login,list FROM watchlist_names_old')
                    c.execute('DROP TABLE watchlist_names_old')

                # Triggers are idempotent; recreate them after any watchlist rebuild.
                for statement in SCHEMA:
                    if statement.startswith('CREATE TRIGGER'):
                        c.execute(statement)
                c.execute('INSERT OR IGNORE INTO watchlist_white_sequence(id,value) VALUES(1,0)')

                # Every white login needs an order row for deterministic sorting
                # and dates. Legacy databases could contain whites entered
                # before the triggers existed and stale rows for non-whites.
                c.execute(
                    "DELETE FROM watchlist_white_order WHERE login NOT IN "
                    "(SELECT login FROM watchlist_names WHERE list='white')"
                )
                stored = c.execute(
                    'SELECT value FROM watchlist_white_sequence WHERE id=1'
                ).fetchone()[0]
                highest = c.execute(
                    'SELECT COALESCE(MAX(seq),0) FROM watchlist_white_order'
                ).fetchone()[0]
                sequence = max(stored, highest)
                missing = c.execute(
                    "SELECT n.login FROM watchlist_names n "
                    "LEFT JOIN watchlist_white_order o ON o.login=n.login "
                    "WHERE n.list='white' AND o.login IS NULL "
                    "ORDER BY n.login COLLATE NOCASE"
                ).fetchall()
                for row in missing:
                    sequence += 1
                    c.execute(
                        "INSERT INTO watchlist_white_order(login,added_at,seq) "
                        "VALUES(?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),?)",
                        (row['login'], sequence),
                    )
                if sequence != stored:
                    c.execute(
                        'UPDATE watchlist_white_sequence SET value=? WHERE id=1',
                        (sequence,),
                    )

                c.execute(
                    "UPDATE watches SET watch_token="
                    "lower(hex(randomblob(16))) WHERE watch_token IS NULL"
                )
                c.execute(
                    "UPDATE outbox SET event_token="
                    "lower(hex(randomblob(16))) WHERE event_token IS NULL"
                )
                c.execute("""UPDATE outbox SET watch_token=(
                    SELECT watch_token FROM watches w
                    WHERE w.channel_id=outbox.channel_id
                      AND w.reward_id=outbox.reward_id
                ) WHERE watch_token IS NULL""")
                c.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
                c.execute('COMMIT')
            except BaseException:
                if c.in_transaction:
                    try:
                        c.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                raise
        finally:
            c.close()

    @classmethod
    @contextmanager
    def open_read(cls, path):
        c = sqlite3.connect(_uri(path, 'ro'), uri=True, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    @classmethod
    @contextmanager
    def open_tx(cls, path):
        c = sqlite3.connect(_uri(path, 'rw'), uri=True, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute('BEGIN IMMEDIATE')
            try:
                yield c
            except BaseException:
                if c.in_transaction:
                    try:
                        c.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                raise
            else:
                c.execute('COMMIT')
        except BaseException:
            if c.in_transaction:
                try:
                    c.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
            raise
        finally:
            c.close()

    @contextmanager
    def read(self):
        with self.open_read(self.path) as c:
            yield c

    @contextmanager
    def tx(self):
        """Соединение с явным BEGIN IMMEDIATE для read-modify-write."""
        with self.open_tx(self.path) as c:
            yield c

    @contextmanager
    def db(self):
        """Compatibility alias of tx() for existing callers and tests."""
        with self.tx() as c:
            yield c
    @staticmethod
    def get(c, key, default=''):
        r=c.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        return r[0] if r else default
    @staticmethod
    def put(c,key,val):
        c.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,str(val)))

    @staticmethod
    def get_bool(c, key, default=False):
        """Read a boolean setting stored as 1/0/true/false/yes/no."""
        raw = Storage.get(c, key, None)
        if raw is None:
            return default
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in ('1', 'true', 'yes', 'on'):
            return True
        if value in ('0', 'false', 'no', 'off'):
            return False
        return default

    @staticmethod
    def put_bool(c, key, value):
        if type(value) is not bool:
            raise ValueError('boolean value required')
        Storage.put(c, key, '1' if value else '0')

    @staticmethod
    def get_int(c, key, default=0, *, minimum=None, maximum=None):
        """Read a SQLite integer setting or return ``default`` when unusable."""
        raw = Storage.get(c, key, None)
        if raw is None:
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            return default
        if not -(2 ** 63) <= value <= 2 ** 63 - 1:
            return default
        if minimum is not None and value < minimum:
            return default
        if maximum is not None and value > maximum:
            return default
        return value

    @staticmethod
    def put_int(c, key, value, *, minimum=None, maximum=None):
        if type(value) is not int:
            raise ValueError('integer value required')
        if not -(2 ** 63) <= value <= 2 ** 63 - 1:
            raise ValueError('integer value out of range')
        if minimum is not None and value < minimum:
            raise ValueError('integer value out of range')
        if maximum is not None and value > maximum:
            raise ValueError('integer value out of range')
        Storage.put(c, key, value)

    @staticmethod
    def get_json(c, key, default=None):
        """Read a JSON setting or return ``default`` for absent/corrupt data."""
        raw = Storage.get(c, key, None)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            return default

    @staticmethod
    def put_json(c, key, value):
        Storage.put(
            c, key,
            json.dumps(value, ensure_ascii=False, separators=(',', ':')),
        )

    @staticmethod
    def stale_after(interval):
        """Unified heartbeat threshold; capped so a huge interval cannot hide a hang."""
        return max(
            cfg.HEARTBEAT_MIN_STALE_SECONDS,
            min(2 * interval + 30, cfg.HEARTBEAT_MAX_STALE_SECONDS),
        )

    @staticmethod
    def heartbeat(c):
        """Return (heartbeat, interval) or raise ValueError for an unusable heartbeat."""
        try:
            interval = int(Storage.get(c, 'interval', str(cfg.DEFAULT_INTERVAL_SECONDS)))
        except (ValueError, TypeError, OverflowError):
            interval = cfg.DEFAULT_INTERVAL_SECONDS
        if not cfg.INTERVAL_MIN_SECONDS <= interval <= cfg.INTERVAL_MAX_SECONDS:
            interval = cfg.DEFAULT_INTERVAL_SECONDS
        try:
            hb = float(Storage.get(c, 'heartbeat', '0'))
        except (ValueError, TypeError, OverflowError) as e:
            raise ValueError('invalid heartbeat') from e
        if not math.isfinite(hb) or hb <= 0:
            raise ValueError('invalid heartbeat')
        return hb, interval

    @staticmethod
    def heartbeat_fresh(hb, interval, now=None):
        """True only for a non-future heartbeat strictly inside ``stale_after``."""
        if type(interval) is not int:
            return False
        if not cfg.INTERVAL_MIN_SECONDS <= interval <= cfg.INTERVAL_MAX_SECONDS:
            return False
        try:
            moment = time.time() if now is None else float(now)
            heartbeat = float(hb)
            threshold = Storage.stale_after(interval)
        except (TypeError, ValueError, OverflowError):
            return False
        age = moment - heartbeat
        return (
            math.isfinite(moment)
            and math.isfinite(heartbeat)
            and 0 <= age < threshold
        )

    @staticmethod
    def heartbeat_ready(c, now=None):
        """Read and validate the collector heartbeat with the shared predicate."""
        try:
            hb, interval = Storage.heartbeat(c)
        except (TypeError, ValueError, OverflowError):
            return False
        return Storage.heartbeat_fresh(hb, interval, now)

    @staticmethod
    def online_ready(c, login):
        """Only accept a recent status while the log collector is current."""
        if not login or Storage.get(c, 'online_source_ok', '0') != '1':
            return False
        if Storage.get(c, 'source_status') != 'ok' or Storage.get(c, 'caught_up') != '1':
            return False
        now = time.time()
        if not Storage.heartbeat_ready(c, now):
            return False
        row = c.execute(
            "SELECT state,collected_at FROM channel_online WHERE login=? COLLATE NOCASE",
            (login,)
        ).fetchone()
        if not row or row['state'] != 'online' or row['collected_at'] is None:
            return False
        try:
            age = now - float(row['collected_at'])
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(age) and 0 <= age <= 3600

    @staticmethod
    def reward_availability(present, enabled, paused, in_stock):
        if not present:
            return 'missing'
        if not enabled:
            return 'disabled'
        if paused:
            return 'paused'
        if not in_stock:
            return 'out_of_stock'
        return 'available'

    @staticmethod
    def _reward_phrase(state):
        return cfg.reward_phrase(state)

    @staticmethod
    def _reward_state(row):
        present = bool(row['present']) if row is not None else False
        enabled = bool(row['enabled']) if present else False
        paused = bool(row['paused']) if present else False
        in_stock = bool(row['in_stock']) if present else True
        cost = row['cost'] if row is not None else None
        title = row['title'] if row is not None else ''
        return (int(present), int(enabled), int(paused), int(in_stock), cost, title or '')

    @staticmethod
    def init_watch_state(c, channel_id, reward_id):
        row = c.execute(
            'SELECT present,enabled,paused,in_stock,cost,title '
            'FROM rewards WHERE channel_id=? AND id=?',
            (channel_id, reward_id)
        ).fetchone()
        state = Storage._reward_state(row)
        c.execute(
            'UPDATE watches SET state_initialized=1,state_present=?,state_enabled=?,'
            'state_paused=?,state_in_stock=?,state_cost=?,state_title=? '
            'WHERE channel_id=? AND reward_id=?',
            (*state, channel_id, reward_id)
        )

    @staticmethod
    def set_reward_notify_global(c, key, value):
        kind = REWARD_NOTIFY_KEYS.get(key)
        if kind is None or not domain_modes.is_valid_flag(value):
            raise ValueError('Invalid reward notification setting')
        Storage.put(c, key, value)
        if value == domain_modes.MODE_NO:
            c.execute('DELETE FROM outbox WHERE kind=?', (kind,))

    @staticmethod
    def process_reward_events(c):
        """Detect net availability/price changes for tracked rewards once caught up."""
        availability_on = domain_modes.resolve_flag(
            Storage.get(
                c, 'reward_availability_global',
                cfg.DEFAULT_REWARD_AVAILABILITY_GLOBAL,
            ),
            cfg.DEFAULT_REWARD_AVAILABILITY_GLOBAL,
        )
        price_on = domain_modes.resolve_flag(
            Storage.get(
                c, 'reward_price_global', cfg.DEFAULT_REWARD_PRICE_GLOBAL
            ),
            cfg.DEFAULT_REWARD_PRICE_GLOBAL,
        )
        rows = c.execute('''
            SELECT w.channel_id,w.reward_id,w.watch_token,
                   w.state_initialized,w.state_present,w.state_enabled,
                   w.state_paused,w.state_in_stock,w.state_cost,w.state_title,
                   ch.login,ch.alerts,
                   r.present AS reward_present,r.enabled AS reward_enabled,
                   r.paused AS reward_paused,r.in_stock AS reward_in_stock,
                   r.cost AS reward_cost,r.title AS reward_title
            FROM watches w
            JOIN channels ch ON ch.id=w.channel_id
            LEFT JOIN rewards r ON r.channel_id=w.channel_id AND r.id=w.reward_id
            WHERE w.state_initialized=0
               OR COALESCE(r.present,0)<>w.state_present
               OR CASE WHEN r.present=1 THEN r.enabled ELSE 0 END<>w.state_enabled
               OR CASE WHEN r.present=1 THEN r.paused ELSE 0 END<>w.state_paused
               OR CASE WHEN r.present=1 THEN r.in_stock ELSE 1 END<>w.state_in_stock
               OR (r.id IS NOT NULL AND COALESCE(r.cost,-1)<>COALESCE(w.state_cost,-1))
               OR (r.id IS NOT NULL AND COALESCE(r.title,'')<>COALESCE(w.state_title,''))
        ''').fetchall()
        if not rows:
            return

        def enqueue(w, kind, message):
            c.execute(
                'INSERT INTO outbox(channel_id,reward_id,message,watch_token,event_token,kind) '
                "VALUES(?,?,?,?,lower(hex(randomblob(16))),?)",
                (w['channel_id'], w['reward_id'], message, w['watch_token'] or '', kind)
            )

        for w in rows:
            has_reward = w['reward_present'] is not None
            cur_present = bool(w['reward_present']) if has_reward else False
            cur_enabled = bool(w['reward_enabled']) if cur_present else False
            cur_paused = bool(w['reward_paused']) if cur_present else False
            cur_in_stock = bool(w['reward_in_stock']) if cur_present else True
            if has_reward:
                cur_cost = w['reward_cost']
                cur_title = w['reward_title'] or ''
            else:
                cur_present = False
                cur_cost = w['state_cost'] if not cur_present else None
                cur_title = w['state_title'] or ''
            cur_avail = Storage.reward_availability(
                cur_present, cur_enabled, cur_paused, cur_in_stock
            )

            old_present = bool(w['state_present'])
            old_enabled = bool(w['state_enabled'])
            old_paused = bool(w['state_paused'])
            old_in_stock = bool(w['state_in_stock']) if w['state_in_stock'] is not None else True
            old_cost = w['state_cost']
            old_title = w['state_title'] or ''
            old_avail = Storage.reward_availability(
                old_present, old_enabled, old_paused, old_in_stock
            )

            new_state = (
                int(cur_present), int(cur_enabled), int(cur_paused),
                int(cur_in_stock), cur_cost, cur_title
            )
            old_state = (
                int(old_present), int(old_enabled), int(old_paused),
                int(old_in_stock), old_cost, old_title
            )
            changed = new_state != old_state
            if not w['state_initialized']:
                changed = True
            if changed:
                if w['watch_token'] is not None:
                    c.execute(
                        'UPDATE watches SET state_initialized=1,state_present=?,'
                        'state_enabled=?,state_paused=?,state_in_stock=?,'
                        'state_cost=?,state_title=? '
                        'WHERE channel_id=? AND reward_id=? AND watch_token=?',
                        (*new_state, w['channel_id'], w['reward_id'], w['watch_token'])
                    )
                else:
                    c.execute(
                        'UPDATE watches SET state_initialized=1,state_present=?,'
                        'state_enabled=?,state_paused=?,state_in_stock=?,'
                        'state_cost=?,state_title=? '
                        'WHERE channel_id=? AND reward_id=?',
                        (*new_state, w['channel_id'], w['reward_id'])
                    )
            if not w['state_initialized'] or not changed:
                continue
            login = w['login'] or ''
            if not login or not w['alerts']:
                continue

            title = cur_title if cur_present else (old_title or cur_title or cfg.REWARD_TITLE_FALLBACK)
            cost = cur_cost if cur_present else old_cost

            if old_present != cur_present:
                if not cur_present:
                    if availability_on:
                        enqueue(w, 'availability', cfg.reward_disappeared(login, title, cost))
                elif availability_on:
                    enqueue(w, 'availability', cfg.reward_reappeared(login, title, cost, cur_avail))
            elif cur_present and old_avail != cur_avail and availability_on:
                if cur_avail == 'available':
                    enqueue(w, 'availability', cfg.reward_available_again(login, title, cost))
                elif old_avail == 'available':
                    enqueue(w, 'availability', cfg.reward_unavailable_again(old_avail, login, title, cost, cur_avail))
                else:
                    enqueue(w, 'availability', cfg.reward_status_changed(login, title, cost, old_avail, cur_avail))

            if (
                price_on and old_present and cur_present and
                old_cost is not None and cur_cost is not None and
                old_cost != cur_cost
            ):
                enqueue(w, 'price', cfg.reward_price_changed(login, title, old_cost, cur_cost))

    @staticmethod
    def evaluate(c, channel_id):
        rows=c.execute('''SELECT w.reward_id,w.fired,w.watch_token,r.title,r.cost,r.enabled,r.present,
              r.paused,r.in_stock,ch.balance,ch.login,ch.alerts
          FROM watches w JOIN channels ch ON ch.id=w.channel_id
          LEFT JOIN rewards r ON r.channel_id=w.channel_id AND r.id=w.reward_id
          WHERE w.channel_id=?''',(channel_id,)).fetchall()
        mode, aggregate = Storage.aggregate(c, channel_id)
        _, online_only = Storage.online_only(c, channel_id)
        online_ok = (not online_only or bool(rows and Storage.online_ready(c, rows[0]['login'])))
        if aggregate and rows:
            eligible = [
                r for r in rows
                if r['present'] and r['enabled'] and not r['paused'] and r['in_stock'] and
                r['balance'] is not None and r['cost'] is not None
            ]
            balance = rows[0]['balance']
            ready = (
                online_ok and all(r['alerts'] for r in rows) and
                len(eligible) == len(rows) and
                balance is not None and
                balance >= sum(r['cost'] for r in eligible)
            )
            if ready and not all(r['fired'] for r in rows):
                message = cfg.reward_ready_aggregate(rows[0]['login'], rows, balance)
                c.execute(
                    "INSERT INTO outbox(channel_id,reward_id,message,watch_token,event_token,kind) "
                    "VALUES(?,?,?,?,lower(hex(randomblob(16))),'ready')",
                    (channel_id, AGGREGATE_REWARD_ID, message, '')
                )
                c.execute(
                    'UPDATE watches SET fired=1 WHERE channel_id=?',
                    (channel_id,)
                )
            elif not ready and any(r['fired'] for r in rows):
                c.execute(
                    "DELETE FROM outbox WHERE channel_id=? AND reward_id=? AND kind='ready'",
                    (channel_id, AGGREGATE_REWARD_ID)
                )
                c.execute(
                    'UPDATE watches SET fired=0 WHERE channel_id=?',
                    (channel_id,)
                )
            return
        for r in rows:
            ready=(online_ok and r['alerts'] and r['present'] and r['enabled'] and
                   not r['paused'] and r['in_stock'] and r['balance'] is not None and
                   r['cost'] is not None and r['balance']>=r['cost'])
            if ready and not r['fired']:
                message=cfg.reward_ready_single(r['login'], r['title'], r['cost'], r['balance'])
                c.execute(
                    "INSERT INTO outbox(channel_id,reward_id,message,watch_token,event_token,kind) "
                    "VALUES(?,?,?,?,lower(hex(randomblob(16))),'ready')",
                    (channel_id, r['reward_id'], message, r['watch_token'])
                )
                c.execute('UPDATE watches SET fired=1 WHERE channel_id=? AND reward_id=?',(channel_id,r['reward_id']))
            elif not ready and r['fired']:
                c.execute("DELETE FROM outbox WHERE channel_id=? AND reward_id=? AND kind='ready'",(channel_id,r['reward_id']))
                c.execute('UPDATE watches SET fired=0 WHERE channel_id=? AND reward_id=?',(channel_id,r['reward_id']))

    @staticmethod
    def retention(c, channel_id):
        mode = domain_modes.normalize_channel_mode(Storage.get(
            c, domain_modes.channel_mode_key('retention', channel_id),
            cfg.DEFAULT_CHANNEL_MODE,
        ))
        global_value = Storage.get(
            c, 'retention_global', cfg.DEFAULT_RETENTION_GLOBAL
        )
        return domain_modes.resolve_mode(mode, global_value)

    @staticmethod
    def aggregate(c, channel_id):
        mode = domain_modes.normalize_channel_mode(Storage.get(
            c, domain_modes.channel_mode_key('aggregate_shortage', channel_id),
            cfg.DEFAULT_CHANNEL_MODE,
        ))
        global_value = Storage.get(
            c, 'aggregate_shortage_global',
            cfg.DEFAULT_AGGREGATE_SHORTAGE_GLOBAL,
        )
        return domain_modes.resolve_mode(mode, global_value)

    @staticmethod
    def online_only(c, channel_id):
        mode = domain_modes.normalize_channel_mode(Storage.get(
            c, domain_modes.channel_mode_key('online_only', channel_id),
            cfg.DEFAULT_CHANNEL_MODE,
        ))
        global_value = Storage.get(
            c, 'online_only_global', cfg.DEFAULT_ONLINE_ONLY_GLOBAL
        )
        return domain_modes.resolve_mode(mode, global_value)

    @staticmethod
    def shortage(c, channel_id, balance, alerts=True):
        if not alerts or balance is None:
            return None
        rows = c.execute("""SELECT r.cost,r.present,r.enabled,r.paused,r.in_stock FROM watches w
            LEFT JOIN rewards r ON r.channel_id=w.channel_id AND r.id=w.reward_id
            WHERE w.channel_id=?""", (channel_id,)).fetchall()
        eligible = [
            r for r in rows
            if r['present'] and r['enabled'] and not r['paused'] and
            r['in_stock'] and r['cost'] is not None
        ]
        if not eligible:
            return None
        _, aggregate = Storage.aggregate(c, channel_id)
        if aggregate and len(eligible) != len(rows):
            return None
        target = sum(r['cost'] for r in eligible) if aggregate else min(r['cost'] for r in eligible)
        return max(0, target - balance)

    @staticmethod
    def reevaluate_channel(c, channel_id, reset=False):
        if reset:
            c.execute("DELETE FROM outbox WHERE channel_id=? AND kind='ready'", (channel_id,))
            c.execute('UPDATE watches SET fired=0 WHERE channel_id=?', (channel_id,))
        Storage.evaluate(c, channel_id)

    @staticmethod
    def set_channel_mode(c, channel_id, key, mode):
        methods = {'retention': Storage.retention, 'aggregate_shortage': Storage.aggregate,
                   'online_only': Storage.online_only}
        if key not in methods or not domain_modes.is_valid_channel_mode(mode):
            raise ValueError('Invalid channel setting')
        getter = methods[key]
        _, old = getter(c, channel_id)
        Storage.put(c, key + ':' + channel_id, mode)
        _, new = getter(c, channel_id)
        if key != 'retention' and old != new:
            Storage.reevaluate_channel(c, channel_id, reset=key == 'aggregate_shortage')

    @staticmethod
    def set_global_mode(c, key, value):
        methods = {'retention_global': Storage.retention,
                   'aggregate_shortage_global': Storage.aggregate,
                   'online_only_global': Storage.online_only}
        if key not in methods or not domain_modes.is_valid_flag(value):
            raise ValueError('Invalid global setting')
        getter = methods[key]
        channels = c.execute('SELECT DISTINCT channel_id FROM watches').fetchall()
        old = {r['channel_id']: getter(c, r['channel_id'])[1] for r in channels}
        Storage.put(c, key, value)
        if key != 'retention_global':
            for cid in old:
                if old[cid] != getter(c, cid)[1]:
                    Storage.reevaluate_channel(c, cid, reset=key == 'aggregate_shortage_global')

    @staticmethod
    def purge_channel(c, login):
        """Remove all stored log-derived data and per-channel settings for a login."""
        if not isinstance(login, str) or not login:
            return 0
        rows = c.execute(
            'SELECT id FROM channels WHERE login=? COLLATE NOCASE',
            (login,)
        ).fetchall()
        for row in rows:
            cid = row['id']
            c.execute('DELETE FROM watches WHERE channel_id=?', (cid,))
            c.execute('DELETE FROM outbox WHERE channel_id=?', (cid,))
            c.execute('DELETE FROM rewards WHERE channel_id=?', (cid,))
            c.execute('DELETE FROM channels WHERE id=?', (cid,))
            for key in domain_modes.CHANNEL_MODE_KEYS:
                c.execute('DELETE FROM settings WHERE key=?', (key + ':' + cid,))
        c.execute(
            'DELETE FROM channel_online WHERE login=? COLLATE NOCASE',
            (login,)
        )
        return len(rows)

    @staticmethod
    def clear_channel_watches(c, channel_id):
        """Remove every tracked reward and queued notification for one channel."""
        c.execute('DELETE FROM watches WHERE channel_id=?', (channel_id,))
        c.execute('DELETE FROM outbox WHERE channel_id=?', (channel_id,))

    @staticmethod
    def toggle_channel_alerts(c, channel_id):
        """Flip the channel alert flag, clearing stale items when disabling it."""
        row = c.execute(
            'SELECT alerts FROM channels WHERE id=?', (channel_id,)
        ).fetchone()
        c.execute(
            'UPDATE channels SET alerts=1-alerts WHERE id=?', (channel_id,)
        )
        if row is not None and row['alerts']:
            c.execute('DELETE FROM outbox WHERE channel_id=?', (channel_id,))
        Storage.evaluate(c, channel_id)

    @staticmethod
    def attach_watch(c, channel_id, reward_id):
        """Track a present reward with a fresh token and initialized state."""
        c.execute(
            "INSERT INTO watches(channel_id,reward_id,watch_token) "
            "VALUES(?,?,lower(hex(randomblob(16))))",
            (channel_id, reward_id)
        )
        Storage.init_watch_state(c, channel_id, reward_id)
        Storage.reevaluate_channel(
            c, channel_id, reset=Storage.aggregate(c, channel_id)[1]
        )

    @staticmethod
    def detach_watch(c, channel_id, reward_id):
        """Stop tracking a reward and drop its queued notifications."""
        removed = c.execute(
            'DELETE FROM watches WHERE channel_id=? AND reward_id=?',
            (channel_id, reward_id)
        ).rowcount
        c.execute(
            'DELETE FROM outbox WHERE channel_id=? AND reward_id=?',
            (channel_id, reward_id)
        )
        if removed and Storage.aggregate(c, channel_id)[1]:
            Storage.reevaluate_channel(c, channel_id, reset=True)
        return removed

    @staticmethod
    def claim_next(c, now, timeout):
        """Claim the oldest pending notification, resetting stale claims first.

        Returns a row dict with ``delivery_token`` or ``None``. Delivery is
        at-least-once: a claim older than ``timeout`` becomes pending again.
        """
        c.execute(
            "UPDATE outbox SET delivery_state='pending',delivery_token=NULL,"
            "sending_since=NULL WHERE delivery_state='sending' "
            "AND (sending_since IS NULL OR sending_since<?)",
            (now - timeout,)
        )
        item = c.execute(
            "SELECT * FROM outbox WHERE delivery_state='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if not item:
            return None
        Storage.evaluate(c, item['channel_id'])
        item = c.execute(
            "SELECT * FROM outbox WHERE id=? AND event_token=? "
            "AND delivery_state='pending'",
            (item['id'], item['event_token'])
        ).fetchone()
        if not item:
            return None
        token = secrets.token_hex(8)
        claimed = c.execute(
            "UPDATE outbox SET delivery_state='sending',delivery_token=?,"
            "sending_since=? WHERE id=? AND event_token=? "
            "AND delivery_state='pending'",
            (token, now, item['id'], item['event_token'])
        ).rowcount
        if claimed != 1:
            return None
        item = dict(item)
        item['delivery_state'] = 'sending'
        item['delivery_token'] = token
        item['sending_since'] = now
        return item

    @staticmethod
    def release_claim(c, item):
        """Return a failed send to the queue so the next loop retries it."""
        return c.execute(
            "UPDATE outbox SET delivery_state='pending',delivery_token=NULL,"
            "sending_since=NULL WHERE id=? AND event_token=? "
            "AND delivery_state='sending' AND delivery_token=?",
            (item['id'], item['event_token'], item['delivery_token'])
        ).rowcount

    @staticmethod
    def confirm_delivery(c, item):
        """Remove a claimed row after a successful send; False if the claim is gone."""
        current = c.execute(
            "SELECT * FROM outbox WHERE id=? AND event_token=? "
            "AND delivery_state='sending' AND delivery_token=?",
            (item['id'], item['event_token'], item['delivery_token'])
        ).fetchone()
        if not current:
            return False
        Storage.delivered(c, current)
        return True

    @staticmethod
    def delivered(c, item):
        current = c.execute(
            'SELECT * FROM outbox WHERE id=? AND event_token=?',
            (item['id'], item['event_token'])
        ).fetchone()
        if not current:
            return

        if current['kind'] != 'ready':
            # Availability/price notifications are one-shot events; they must
            # never untrack the reward, even when retention is disabled.
            c.execute(
                'DELETE FROM outbox WHERE id=? AND event_token=?',
                (current['id'], current['event_token'])
            )
            return

        _, retain = Storage.retention(c, current['channel_id'])
        if not retain:
            if current['reward_id'] == AGGREGATE_REWARD_ID:
                c.execute(
                    'DELETE FROM watches WHERE channel_id=?',
                    (current['channel_id'],)
                )
            elif current['watch_token']:
                c.execute(
                    'DELETE FROM watches WHERE channel_id=? '
                    'AND reward_id=? AND watch_token=?',
                    (
                        current['channel_id'],
                        current['reward_id'],
                        current['watch_token'],
                    )
                )

        c.execute(
            'DELETE FROM outbox WHERE id=? AND event_token=?',
            (current['id'], current['event_token'])
        )
