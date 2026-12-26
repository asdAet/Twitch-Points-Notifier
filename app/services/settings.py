"""Global and per-channel settings use cases.

The compatibility facade in ``app.services.miner`` re-exports these functions.
The facade is imported lazily inside every operation so tests and callers that
patch ``miner.DB``, ``miner.read_db``/``miner.write_db`` or ``miner.safe_int``
keep working without a module-level circular import.
"""
import time

from app import config as cfg
from app.domain import logins as domain_logins
from app.domain import modes as domain_modes
from app.domain.errors import Problem
from app.infrastructure.storage import Storage


def find_channel(c, name):
    name = domain_logins.login_value(name)
    rows = c.execute(
        'SELECT * FROM channels WHERE login=? COLLATE NOCASE', (name,)
    ).fetchall()
    if not rows:
        raise Problem(404, cfg.ERR_CHANNEL_DATA_MISSING)
    if len(rows) != 1:
        raise Problem(409, cfg.ERR_DUPLICATE_SNAPSHOTS)
    return rows[0]


def watches_update(name, reward_id, enabled):
    from app.services import miner

    if type(enabled) is not bool:
        raise Problem(400, cfg.ERR_ENABLED_BOOL)
    if (
        not isinstance(reward_id, str)
        or not reward_id
        or len(reward_id) > cfg.REWARD_ID_MAX_LENGTH
    ):
        raise Problem(400, cfg.ERR_INVALID_REWARD_ID)
    with miner.write_db() as (c, storage):
        ch = find_channel(c, name)
        cid = ch['id']
        reward = c.execute(
            'SELECT present FROM rewards WHERE channel_id=? AND id=?',
            (cid, reward_id),
        ).fetchone()
        selected = c.execute(
            'SELECT 1 FROM watches WHERE channel_id=? AND reward_id=?',
            (cid, reward_id),
        ).fetchone()
        if enabled:
            if not reward or not reward['present']:
                raise Problem(404, cfg.ERR_REWARD_MISSING)
            if not selected:
                c.execute(
                    "INSERT INTO watches(channel_id,reward_id,watch_token) "
                    "VALUES(?,?,lower(hex(randomblob(16))))",
                    (cid, reward_id),
                )
                storage.init_watch_state(c, cid, reward_id)
                storage.reevaluate_channel(
                    c, cid, reset=storage.aggregate(c, cid)[1]
                )
        else:
            c.execute(
                'DELETE FROM watches WHERE channel_id=? AND reward_id=?',
                (cid, reward_id),
            )
            c.execute(
                'DELETE FROM outbox WHERE channel_id=? AND reward_id=?',
                (cid, reward_id),
            )
            if selected and storage.aggregate(c, cid)[1]:
                storage.reevaluate_channel(c, cid, reset=True)
        return {'ok': True, 'enabled': enabled}


def clear_watches(name):
    from app.services import miner

    with miner.write_db() as (c, _storage):
        ch = find_channel(c, name)
        cid = ch['id']
        num = c.execute(
            'DELETE FROM watches WHERE channel_id=?', (cid,)
        ).rowcount
        c.execute('DELETE FROM outbox WHERE channel_id=?', (cid,))
        return {'ok': True, 'removed': num}


def channel_options(name, payload=None):
    from app.services import miner

    db = miner.write_db() if payload is not None else miner.read_db()
    with db as (c, storage):
        ch = find_channel(c, name)
        cid = ch['id']
        if payload is not None:
            domain_modes.validate_channel_options(payload)
            if 'alerts' in payload:
                c.execute(
                    'UPDATE channels SET alerts=? WHERE id=?',
                    (int(payload['alerts']), cid),
                )
                if not payload['alerts']:
                    c.execute(
                        'DELETE FROM outbox WHERE channel_id=?', (cid,)
                    )
                storage.evaluate(c, cid)
            for key in domain_modes.CHANNEL_MODE_KEYS:
                if key in payload:
                    storage.set_channel_mode(c, cid, key, payload[key])
            ch = find_channel(c, name)
        mode, effective = storage.retention(c, cid)
        aggregate_mode, aggregate_effective = storage.aggregate(c, cid)
        online_mode, online_effective = storage.online_only(c, cid)
        return {
            'login': ch['login'],
            'alerts': bool(ch['alerts']),
            'retention': mode,
            'retain_effective': effective,
            'aggregate_shortage': aggregate_mode,
            'aggregate_effective': aggregate_effective,
            'online_only': online_mode,
            'online_only_effective': online_effective,
        }


def global_values(c):
    """Normalized ``yes``/``no`` values for every global flag."""
    return {
        key: domain_modes.normalize_global_flag(
            Storage.get(c, key, default), default
        )
        for key, default in domain_modes.GLOBAL_SETTING_DEFAULTS.items()
    }


def global_flags(c):
    """Effective booleans for every global flag."""
    return {
        key: value == domain_modes.MODE_YES
        for key, value in global_values(c).items()
    }


def global_enabled(c, key):
    """Effective boolean for one global flag, tolerating corrupt storage."""
    try:
        default = domain_modes.GLOBAL_SETTING_DEFAULTS[key]
    except KeyError as error:
        raise ValueError('invalid global setting') from error
    return domain_modes.resolve_flag(Storage.get(c, key, default), default)


def set_global_flag(c, storage, key, value):
    """Persist one validated global flag through its owning storage rule."""
    if key not in domain_modes.GLOBAL_SETTING_DEFAULTS:
        raise ValueError('invalid global setting')
    if not domain_modes.is_valid_flag(value):
        raise ValueError('invalid global flag')
    if key in domain_modes.GLOBAL_MODE_KEY_SET:
        storage.set_global_mode(c, key, value)
    elif key == 'hide_default_rewards':
        storage.put(c, key, value)
    else:
        storage.set_reward_notify_global(c, key, value)
    return value


def toggle_global_flag(c, storage, key):
    """Flip one global flag and return the new ``yes``/``no`` value."""
    value = (
        domain_modes.MODE_NO if global_enabled(c, key)
        else domain_modes.MODE_YES
    )
    return set_global_flag(c, storage, key, value)


def settings(payload=None):
    from app.services import miner

    db = miner.write_db() if payload is not None else miner.read_db()
    with db as (c, storage):
        if payload is not None:
            domain_modes.validate_settings(payload)
            if 'interval' in payload:
                storage.put(c, 'interval', payload['interval'])
                storage.put(c, 'refresh_request', time.time_ns())
            for key in domain_modes.GLOBAL_SETTING_DEFAULTS:
                if key in payload:
                    set_global_flag(c, storage, key, payload[key])

        return {
            'interval': miner.safe_int(
                storage.get(
                    c, 'interval', str(cfg.DEFAULT_INTERVAL_SECONDS)
                ),
                cfg.DEFAULT_INTERVAL_SECONDS,
            ),
            **global_values(c),
        }


def refresh():
    from app.services import miner

    with miner.write_db() as (c, storage):
        storage.put(c, 'refresh_request', time.time_ns())
        return {
            'ok': True,
            'status': 'requested',
            'scan_seq': miner.safe_int(storage.get(c, 'scan_seq', '0'), 0),
        }


# --- Connection-level read helpers for the Telegram service -----------------

def channel_row(c, row_id):
    return c.execute(
        "SELECT rowid,* FROM channels WHERE rowid=? AND login<>''", (row_id,)
    ).fetchone()


def channels_with_watch(c):
    return {
        row['login'].lower(): row for row in c.execute(
            """SELECT ch.*,EXISTS(SELECT 1 FROM watches w
               WHERE w.channel_id=ch.id) AS has_watch
               FROM channels ch WHERE login<>''"""
        ).fetchall()
    }


def channel_rows(c, watched=False):
    where = "WHERE ch.login<>''"
    if watched:
        where += (
            " AND ch.alerts=1 AND EXISTS (SELECT 1 FROM watches w "
            "WHERE w.channel_id=ch.id)"
        )
    return c.execute(
        f"SELECT ch.rowid,ch.*,EXISTS(SELECT 1 FROM watches w "
        f"WHERE w.channel_id=ch.id) AS has_watch "
        f"FROM channels ch {where} ORDER BY login"
    ).fetchall()


def channel_watch_count(c, channel_id):
    return c.execute(
        'SELECT count(*) FROM watches WHERE channel_id=?', (channel_id,)
    ).fetchone()[0]


def channel_rewards(c, channel_id):
    return c.execute(
        '''SELECT r.rowid,r.*, w.reward_id IS NOT NULL AS selected
           FROM rewards r LEFT JOIN watches w
             ON w.channel_id=r.channel_id AND w.reward_id=r.id
           WHERE r.channel_id=? AND (r.present=1 OR w.reward_id IS NOT NULL)
           ORDER BY r.present DESC, r.title COLLATE NOCASE''',
        (channel_id,),
    ).fetchall()


def outbox_count(c):
    return c.execute('SELECT count(*) FROM outbox').fetchone()[0]


def reward_row(c, reward_row_id):
    return c.execute(
        'SELECT r.*,ch.rowid AS chrow FROM rewards r '
        'JOIN channels ch ON ch.id=r.channel_id WHERE r.rowid=?',
        (reward_row_id,),
    ).fetchone()


def watch_selected(c, channel_id, reward_id):
    return c.execute(
        'SELECT 1 FROM watches WHERE channel_id=? AND reward_id=?',
        (channel_id, reward_id),
    ).fetchone() is not None
