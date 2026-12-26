"""Single coordinator for run.py + SQLite list/watchlist mutations.

Every write follows the fixed order ``miner.LOCK`` -> run.py file flock ->
SQLite transaction (via ``miner._config_mutation``), writes run.py in place
once and rolls the file back if the DB transaction fails.
"""
import time
from datetime import datetime, timezone

from app import config as cfg
from app.domain.errors import Problem
from app.domain.logins import list_value, login_value, operation_id_value

# Kept as a module constant: existing operation rows live for 30 days.
OPERATIONS_RETENTION_SECONDS = 30 * 86400


def lists_get():
    from app.services import miner
    with miner.read_db() as (c, _storage):
        result = {'white': [], 'black': []}
        for row in c.execute(
            "SELECT w.login,w.list FROM watchlist_names AS w "
            "LEFT JOIN watchlist_white_order AS o ON o.login=w.login "
            "ORDER BY CASE WHEN w.list='white' THEN o.seq END DESC, "
            "w.login COLLATE NOCASE"
        ):
            if row['list'] != 'none':
                result[row['list']].append(row['login'])
        return result


def white_dates_get():
    from app.services import miner
    with miner.read_db() as (c, _):
        return {
            r['login']: {'added_at': r['added_at'], 'seq': r['seq']}
            for r in c.execute(
                "SELECT o.login,o.added_at,o.seq FROM watchlist_white_order o "
                "JOIN watchlist_names w ON w.login=o.login WHERE w.list='white'"
            )
        }


def white_dates_import(payload):
    # One-time migration of legacy userscript timestamps, only before first switch.
    from app.services import miner
    if not isinstance(payload, dict):
        raise Problem(400, cfg.ERR_INVALID_WHITE_DATES)
    values = payload.get('dates')
    if set(payload) != {'dates'} or not isinstance(values, dict):
        raise Problem(400, cfg.ERR_INVALID_WHITE_DATES)
    parsed = []
    for name, ms in values.items():
        login = login_value(name)
        if type(ms) is not int or not 946684800000 <= ms <= 4102444800000:
            raise Problem(400, cfg.ERR_INVALID_WHITELIST_DATE)
        date = datetime.fromtimestamp(
            ms / 1000, timezone.utc
        ).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        parsed.append((login, date))
    with miner.write_db() as (c, storage):
        active = storage.get(c, 'channel_profile_active', '')
        if active and storage.get(c, 'channel_profile_date_migration_open', '0') != '1':
            raise Problem(409, cfg.ERR_DATE_MIGRATION_CLOSED)
        for name, date in parsed:
            if not c.execute(
                "SELECT 1 FROM watchlist_names WHERE login=? AND list='white'",
                (name,),
            ).fetchone():
                continue
            exists = c.execute(
                'SELECT 1 FROM watchlist_white_order WHERE login=?', (name,)
            ).fetchone()
            if exists:
                c.execute(
                    'UPDATE watchlist_white_order SET added_at=? WHERE login=?',
                    (date, name),
                )
            else:
                c.execute(
                    'UPDATE watchlist_white_sequence SET value=value+1 WHERE id=1'
                )
                c.execute(
                    'INSERT INTO watchlist_white_order(login,added_at,seq) '
                    'VALUES(?,?,(SELECT value FROM watchlist_white_sequence WHERE id=1))',
                    (name, date),
                )
    return {'ok': True}


def set_watchlist_member(c, storage, login, value):
    """Apply the canonical watchlist invariant for one login in the open tx.

    A transition to the blacklist purges stored channel data and removes the
    login from the miner-config sync state. Returns the previous list value.
    """
    login = login_value(login)
    previous = c.execute(
        'SELECT list FROM watchlist_names WHERE login=?', (login,)
    ).fetchone()
    previous = previous['list'] if previous else None
    c.execute(
        "INSERT INTO watchlist_names(login,list) VALUES(?,?) "
        "ON CONFLICT(login) DO UPDATE SET list=excluded.list",
        (login, value),
    )
    if value == 'black':
        if previous != 'black':
            storage.purge_channel(c, login)
        c.execute("DELETE FROM miner_config_state WHERE login=?", (login,))
    return previous


def prune_operations(c, keep_ids, now):
    from app.services import miner
    cutoff = now - miner.OPERATIONS_RETENTION_SECONDS
    keep = set(keep_ids or ())
    if keep:
        placeholders = ','.join('?' * len(keep))
        c.execute(
            'DELETE FROM watchlist_operations WHERE created_at IS NOT NULL '
            'AND created_at < ? AND id NOT IN (' + placeholders + ')',
            (cutoff, *sorted(keep)),
        )
    else:
        c.execute(
            'DELETE FROM watchlist_operations WHERE created_at IS NOT NULL '
            'AND created_at < ?',
            (cutoff,),
        )


def lists_put(name, payload):
    from app.services import miner
    name = login_value(name)
    if not isinstance(payload, dict) or set(payload) not in ({'list'}, {'list', 'operation_id'}):
        raise Problem(400, cfg.ERR_EXPECTED_LIST_VALUE)
    value = list_value(payload['list'])
    op = payload.get('operation_id')
    if op is not None:
        op = operation_id_value(op)
    with miner._config_mutation() as (mutation, old, c, storage):
        now = time.time()
        miner.prune_operations(c, {op} if op else set(), now)
        # Idempotency is checked before any side effect: a replayed operation
        # must not delete the channel from run.py again after a manual re-add.
        if op:
            prior = c.execute(
                'SELECT login,list FROM watchlist_operations WHERE id=?', (op,)
            ).fetchone()
            if prior:
                if prior['login'] != name or prior['list'] != value:
                    raise Problem(409, cfg.ERR_OPERATION_REUSED)
                return {'ok': True, 'login': name, 'list': payload['list'],
                        'applied': False}
        # Moving a channel to the blacklist also removes it from the miner.
        # The file edit and the DB list/purge/operation update share one
        # transaction so a concurrent reader never observes a half-applied state.
        if value == 'black':
            mutation.replace(miner._config_without_logins(old, [name]))
        set_watchlist_member(c, storage, name, value)
        applied = True
        if op:
            cur = c.execute(
                'INSERT INTO watchlist_operations(id,login,list,created_at) '
                'VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING',
                (op, name, value, int(now)),
            )
            applied = cur.rowcount == 1
    return {'ok': True, 'login': name, 'list': payload['list'], 'applied': applied}


def _validated_batch(payload):
    if not isinstance(payload, dict) or set(payload) != {'operations'}:
        raise Problem(400, cfg.ERR_BATCH_OPERATIONS)
    raw = payload['operations']
    if not isinstance(raw, list) or not 1 <= len(raw) <= cfg.BATCH_OPERATIONS_MAX:
        raise Problem(400, cfg.ERR_BATCH_OPERATIONS)
    operations = []
    logins = set()
    ids = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {'login', 'list', 'operation_id'}:
            raise Problem(400, cfg.ERR_BATCH_OPERATION)
        login = login_value(item['login'])
        value = list_value(item['list'])
        op = operation_id_value(item['operation_id'])
        if login in logins:
            raise Problem(400, cfg.ERR_BATCH_DUPLICATE_LOGINS)
        if op in ids:
            raise Problem(400, cfg.ERR_BATCH_DUPLICATE_IDS)
        logins.add(login)
        ids.add(op)
        operations.append({'operation_id': op, 'login': login, 'list': value})
    return operations


def _config_without_logins(data, logins):
    from app.services import miner
    _, _, items = miner.parse_config(data)
    present = {item['login'] for item in items}
    result = data
    for login in logins:
        if login in present:
            result = miner.modify(result, 'delete', login)
    return result


def _apply_batch_operations(c, storage, operations):
    for item in operations:
        if not item['applied']:
            continue
        login, value = item['login'], item['list']
        set_watchlist_member(c, storage, login, value)
        c.execute(
            'INSERT INTO watchlist_operations(id,login,list,created_at) VALUES(?,?,?,?)',
            (item['operation_id'], login, value, item['created_at']),
        )


def lists_batch(payload):
    from app.services import miner
    operations = miner._validated_batch(payload)
    incoming_ids = {item['operation_id'] for item in operations}
    with miner._config_mutation() as (mutation, old, c, storage):
        now = time.time()
        miner.prune_operations(c, incoming_ids, now)
        placeholders = ','.join('?' * len(incoming_ids))
        existing = {
            row['id']: (row['login'], row['list'])
            for row in c.execute(
                'SELECT id,login,list FROM watchlist_operations '
                'WHERE id IN (' + placeholders + ')',
                tuple(sorted(incoming_ids)),
            )
        }
        # Validate every incoming ID and target before any side effect.
        for item in operations:
            prior = existing.get(item['operation_id'])
            if prior is not None:
                if prior != (item['login'], item['list']):
                    raise Problem(409, cfg.ERR_OPERATION_REUSED)
                item['applied'] = False
            else:
                item['applied'] = True
                item['created_at'] = int(now)
        new_black = [
            item['login'] for item in operations
            if item['applied'] and item['list'] == 'black'
        ]
        if new_black:
            mutation.replace(miner._config_without_logins(old, new_black))
        miner._apply_batch_operations(c, storage, operations)
    return {'ok': True, 'results': [
        {
            'operation_id': item['operation_id'],
            'login': item['login'],
            'list': None if item['list'] == 'none' else item['list'],
            'applied': item['applied'],
        }
        for item in operations
    ]}


def lists_import(payload):
    """Merge imported names into the canonical lists (upsert, never a full replace).

    The userscript uploads large lists in chunks, so absent names must survive.
    """
    from app.services import miner
    if not isinstance(payload, dict) or set(payload) != {'white', 'black'}:
        raise Problem(400, cfg.ERR_EXPECTED_LISTS)
    white, black = payload['white'], payload['black']
    if (not isinstance(white, list) or not isinstance(black, list)
            or len(white) + len(black) > cfg.LIST_IMPORT_LIMIT):
        raise Problem(400, cfg.ERR_LIST_LIMIT)
    white = [login_value(x) for x in white]
    black = [login_value(x) for x in black]
    if (len(set(white)) != len(white) or len(set(black)) != len(black)
            or set(white) & set(black)):
        raise Problem(400, cfg.ERR_DUPLICATE_NAMES)
    # Imported blacklist entries must also leave run.py, otherwise the
    # background reconciler would immediately whitelist them again.
    with miner._config_mutation() as (mutation, old, c, storage):
        miner_logins = set()
        if black:
            _, _, items = miner.parse_config(old)
            miner_logins = {x['login'] for x in items} & set(black)
            mutation.replace(miner._config_without_logins(old, miner_logins))
        for name in white:
            set_watchlist_member(c, storage, name, 'white')
        # Purge data only for channels that actually became blacklist members.
        for name in black:
            set_watchlist_member(c, storage, name, 'black')
    return miner.lists_get()
