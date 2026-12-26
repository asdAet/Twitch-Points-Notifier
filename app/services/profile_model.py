"""Capture channel settings without storing log data or global configuration."""
import base64
import binascii
from datetime import datetime

from app import config as cfg
from app.domain import logins as domain_logins
from app.domain import modes as domain_modes
from app.domain.errors import Problem as DomainProblem
from app.services import miner

MODES = domain_modes.CHANNEL_MODE_KEYS
_MODE_VALUES = domain_modes.CHANNEL_MODE_VALUES
_LIST_KINDS = ('white', 'black', 'none')

# Snapshot stores only the literal list slice, not the surrounding run.py.
_LIST_PREFIX = (
    b"import twitch_miner\n"
    b"from twitch_miner import Streamer, StreamerSettings\n"
    b"twitch_miner.mine("
)
_LIST_SUFFIX = b")\n"


def _list_parts(data):
    lines, node, items = miner.parse_config(data)
    start, end = miner.bounds(lines, node)
    return start, end, [item['login'] for item in items]


def decode_miner_list(encoded_list):
    """Decode ``miner_list_b64`` and return ``(list_bytes, logins)``.

    Raises ``ValueError`` for invalid base64, a non-list value or malformed
    Streamer entries. The list must be the complete literal argument slice.
    """
    if not isinstance(encoded_list, str):
        raise ValueError('Invalid miner list')
    try:
        list_bytes = base64.b64decode(encoded_list, validate=True)
    except (ValueError, binascii.Error) as e:
        raise ValueError('Invalid miner list') from e
    wrapped = _LIST_PREFIX + list_bytes + _LIST_SUFFIX
    try:
        lines, node, items = miner.parse_config(wrapped)
    except Exception as e:
        raise ValueError('Invalid miner list') from e
    start, end = miner.bounds(lines, node)
    if wrapped[start:end] != list_bytes:
        raise ValueError('Invalid miner list')
    return list_bytes, [item['login'] for item in items]


def replace_miner_list(data, encoded_list, expected_logins):
    if not isinstance(encoded_list, str) or not isinstance(expected_logins, list):
        raise ValueError('Invalid miner list')
    if any(not isinstance(login, str) for login in expected_logins):
        raise ValueError('Invalid miner list')
    try:
        list_bytes = base64.b64decode(encoded_list, validate=True)
    except (ValueError, binascii.Error) as e:
        raise ValueError('Invalid miner list') from e
    start, end, _ = _list_parts(data)
    result = data[:start] + list_bytes + data[end:]
    new_start, new_end, logins = _list_parts(result)
    if (new_start, new_end) != (start, start + len(list_bytes)) or logins != expected_logins:
        raise ValueError('Miner list does not match channel entries')
    return result


def capture(c, data):
    """Capture only per-channel configuration; caller supplies an SQLite transaction."""
    settings = []
    for ch in c.execute('SELECT id, login, alerts FROM channels WHERE login<>\'\'').fetchall():
        channel_id = ch['id']
        modes = {k: miner_storage_get(c, k + ':' + channel_id, 'inherit') for k in MODES}
        if any(v not in ('inherit', 'yes', 'no') for v in modes.values()):
            raise ValueError('Invalid channel setting')
        watches = [x[0] for x in c.execute('SELECT reward_id FROM watches WHERE channel_id=? ORDER BY reward_id', (channel_id,))]
        if ch['alerts'] != 1 or watches or any(v != 'inherit' for v in modes.values()):
            settings.append({'id': channel_id, 'login': ch['login'], 'alerts': bool(ch['alerts']), 'modes': modes, 'watches': watches})
    lists = [dict(row) for row in c.execute('SELECT w.login,w.list,o.added_at,o.seq FROM watchlist_names w LEFT JOIN watchlist_white_order o ON o.login=w.login ORDER BY w.login COLLATE NOCASE')]
    start, end, logins = _list_parts(data)
    return {'version': 1, 'miner_list_b64': base64.b64encode(data[start:end]).decode('ascii'), 'miner_logins': logins, 'lists': lists, 'channels': settings}


def _login(value):
    """Normalize a login; an invalid login in a snapshot is corrupt data."""
    try:
        return domain_logins.login_value(value)
    except DomainProblem as e:
        raise ValueError('invalid login') from e


def _validate_added_at(value):
    if not isinstance(value, str) or not value:
        raise ValueError('invalid white list date')
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError) as e:
        raise ValueError('invalid white list date') from e


def validate_snapshot(snap, login=None):
    """Return a normalized copy of a profile snapshot, or raise ValueError.

    Runs before any database mutation so a corrupt profile cannot leave a
    half-restored state or surface as a generic sqlite3 error.
    """
    normalize_login = login or _login
    if not isinstance(snap, dict):
        raise ValueError('invalid snapshot')
    if type(snap.get('version')) is not int or snap['version'] != 1:
        raise ValueError('invalid snapshot')
    raw_lists = snap.get('lists')
    raw_channels = snap.get('channels')
    if not isinstance(raw_lists, list) or not isinstance(raw_channels, list):
        raise ValueError('invalid snapshot')
    encoded_list = snap.get('miner_list_b64')
    if not isinstance(encoded_list, str):
        raise ValueError('invalid miner list')
    raw_logins = snap.get('miner_logins')
    if not isinstance(raw_logins, list):
        raise ValueError('invalid miner logins')

    miner_logins = []
    seen_logins = set()
    for value in raw_logins:
        normalized = normalize_login(value)
        if normalized in seen_logins:
            raise ValueError('duplicate miner login')
        seen_logins.add(normalized)
        miner_logins.append(normalized)
    _, parsed_logins = decode_miner_list(encoded_list)
    if parsed_logins != miner_logins:
        raise ValueError('Miner list does not match channel entries')

    lists = []
    seen_list_logins = set()
    white_seqs = set()
    for item in raw_lists:
        if not isinstance(item, dict) or any(
            k not in item for k in ('login', 'list', 'added_at', 'seq')
        ):
            raise ValueError('invalid list entry')
        login = normalize_login(item['login'])
        kind = item['list']
        if kind not in _LIST_KINDS:
            raise ValueError('invalid list')
        if login in seen_list_logins:
            raise ValueError('duplicate list login')
        seen_list_logins.add(login)
        added_at, seq = item['added_at'], item['seq']
        if kind == 'white':
            if not (added_at is None and seq is None):
                if not isinstance(added_at, str) or type(seq) is not int:
                    raise ValueError('invalid white list date')
                _validate_added_at(added_at)
                if seq < 1:
                    raise ValueError('invalid white list date')
                if seq in white_seqs:
                    raise ValueError('duplicate white order')
                white_seqs.add(seq)
        elif added_at is not None or seq is not None:
            raise ValueError('invalid list date')
        lists.append({
            'login': login, 'list': kind, 'added_at': added_at, 'seq': seq,
        })

    channels = []
    seen_channels = set()
    for entry in raw_channels:
        if not isinstance(entry, dict) or any(
            k not in entry for k in ('id', 'login', 'alerts', 'modes', 'watches')
        ):
            raise ValueError('invalid channel entry')
        channel_id = entry['id']
        if not isinstance(channel_id, str) or not channel_id:
            raise ValueError('invalid channel')
        if channel_id in seen_channels:
            raise ValueError('duplicate channel')
        seen_channels.add(channel_id)
        login = normalize_login(entry['login'])
        if type(entry['alerts']) is not bool:
            raise ValueError('invalid channel')
        modes = entry['modes']
        if not isinstance(modes, dict) or set(modes) != set(MODES):
            raise ValueError('invalid modes')
        for key in MODES:
            if modes[key] not in _MODE_VALUES:
                raise ValueError('invalid mode')
        watches = entry['watches']
        if not isinstance(watches, list):
            raise ValueError('invalid watches')
        unique = set()
        for reward_id in watches:
            if (
                not isinstance(reward_id, str)
                or not reward_id
                or len(reward_id) > cfg.REWARD_ID_MAX_LENGTH
            ):
                raise ValueError('invalid reward id')
            if reward_id in unique:
                raise ValueError('duplicate reward id')
            unique.add(reward_id)
        channels.append({
            'id': channel_id,
            'login': login,
            'alerts': entry['alerts'],
            'modes': {key: modes[key] for key in MODES},
            'watches': list(watches),
        })

    result = dict(snap)
    result['miner_list_b64'] = encoded_list
    result['miner_logins'] = miner_logins
    result['lists'] = lists
    result['channels'] = channels
    return result


def miner_storage_get(c, key, default):
    r = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return r[0] if r else default


def empty_snapshot():
    return {'version': 1, 'miner_list_b64': base64.b64encode(b'[]').decode('ascii'), 'miner_logins': [], 'lists': [], 'channels': []}
