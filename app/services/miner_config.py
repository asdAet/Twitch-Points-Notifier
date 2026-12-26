"""Miner run.py parsing and configuration use cases.

Pure parse/modify helpers never touch SQLite or the filesystem. The service
entry points resolve the shared runtime bindings (``miner.CONFIG``,
``miner.LOCK``, ``miner.write_db`` ...) lazily through the compatibility
facade so tests and callers can keep patching ``app.services.miner``.
"""
import ast
import io
import json
import tokenize

from app import config as cfg
from app import runtime
from app.domain.errors import Problem
from app.domain.logins import login_value

OPTIONS = ('make_predictions', 'follow_raid', 'claim_drops', 'watch_streak')


def offset(lines, line, col):
    bom = 3 if line == 1 and lines and lines[0].startswith(b'\xef\xbb\xbf') else 0
    return sum(len(x) for x in lines[:line-1]) + col + bom


def bounds(lines, node):
    return offset(lines, node.lineno, node.col_offset), offset(
        lines, node.end_lineno, node.end_col_offset
    )


def ident(node, name):
    return isinstance(node, ast.Name) and node.id == name


def parse_config(data):
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        if encoding not in ('utf-8', 'utf-8-sig'):
            raise Problem(409, cfg.ERR_ENCODING)
        tree = ast.parse(data)
    except (UnicodeDecodeError, SyntaxError, LookupError, ValueError):
        raise Problem(409, cfg.ERR_INVALID_PYTHON)
    lines = data.splitlines(keepends=True)
    candidates = []
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == 'mine'
                and ident(n.func.value, 'twitch_miner')):
            v = n.args[0] if n.args else next(
                (k.value for k in n.keywords if k.arg == 'streamers'), None
            )
            if isinstance(v, ast.List):
                candidates.append(v)
    if len(candidates) != 1:
        raise Problem(409, cfg.ERR_EXPECTED_LIST)
    lst = candidates[0]
    items = []
    seen = set()
    for n in lst.elts:
        if (not isinstance(n, ast.Call) or not ident(n.func, 'Streamer')
                or not n.args or not isinstance(n.args[0], ast.Constant)
                or not isinstance(n.args[0].value, str)):
            raise Problem(409, cfg.ERR_UNSUPPORTED_LIST_ITEM)
        try:
            login = login_value(n.args[0].value)
        except Problem:
            raise Problem(409, cfg.ERR_INVALID_CHANNEL_NAME)
        if login in seen:
            raise Problem(409, cfg.ERR_DUPLICATE_CHANNEL.format(login=login))
        seen.add(login)
        st = next((k.value for k in n.keywords if k.arg == 'settings'), None)
        settings = {key: None for key in OPTIONS}
        if isinstance(st, ast.Call) and ident(st.func, 'StreamerSettings'):
            setting_names = []
            for k in st.keywords:
                if (k.arg in OPTIONS and isinstance(k.value, ast.Constant)
                        and type(k.value.value) is bool):
                    settings[k.arg] = k.value.value
                if k.arg in OPTIONS:
                    if k.arg in setting_names:
                        raise Problem(409, cfg.ERR_DUPLICATE_SETTING.format(field=k.arg))
                    setting_names.append(k.arg)
        items.append({'login': login, 'settings': settings, 'node': n,
                      'settings_node': st})
    return lines, lst, items


def commas(data, start, end):
    # The gap between two complete list elements (or an element and "]") can only
    # contain whitespace, comments, line continuations and top-level commas.
    # Scan bytes directly: tokenize behaves differently across Python versions.
    found = []
    i = start
    while i < end:
        ch = data[i:i+1]
        if ch == b'#':
            nl = data.find(b'\n', i, end)
            i = end if nl < 0 else nl + 1
            continue
        if ch == b',':
            found.append(i)
        elif ch not in b' \t\r\n\x0c\\':
            raise Problem(409, cfg.ERR_UNSUPPORTED_LIST_FORMAT)
        i += 1
    return found


def modify(data, method, name=None, payload=None):
    lines, lst, items = parse_config(data)
    payload = payload or {}
    valid = {'login', *OPTIONS}
    if set(payload) - valid:
        raise Problem(400, cfg.ERR_UNKNOWN_FIELDS.format(
            fields=', '.join(sorted(set(payload) - valid))
        ))
    for k in OPTIONS:
        if k in payload and type(payload[k]) is not bool:
            raise Problem(400, cfg.ERR_FIELD_BOOL.format(field=k))
    entries = {x['login']: x for x in items}
    changes = []
    if method == 'add':
        new = login_value(payload.get('login'))
        if new in entries:
            raise Problem(409, cfg.ERR_CHANNEL_EXISTS)
        settings = {k: payload.get(k, k != 'make_predictions') for k in OPTIONS}
        init = ('Streamer(' + json.dumps(new) + ', settings=StreamerSettings('
                + ', '.join(f'{k}={settings[k]}' for k in OPTIONS) + '))')
        _, end = bounds(lines, lst)
        close = end - 1
        if items:
            last_end = bounds(lines, items[-1]['node'])[1]
            if not commas(data, last_end, close):
                changes.append((last_end, last_end, b','))
            start = bounds(lines, items[-1]['node'])[0]
            before = data[data.rfind(b'\n', 0, start)+1:start]
            indent = before if not before.strip() else b'    '
        else:
            indent = b'    '
        changes.append((close, close, b'\n' + indent + init.encode() + b',\n'))
    else:
        name = login_value(name)
        if name not in entries:
            raise Problem(404, cfg.ERR_CHANNEL_NOT_FOUND)
        item = entries[name]
        node = item['node']
        start, end = bounds(lines, node)
        if method == 'delete':
            index = items.index(item)
            close = bounds(lines, lst)[1] - 1
            after = (bounds(lines, items[index+1]['node'])[0]
                     if index+1 < len(items) else close)
            c = commas(data, end, after)
            if c:
                changes.extend([(start, end, b''), (c[0], c[0]+1, b'')])
            elif index > 0:
                prev_end = bounds(lines, items[index-1]['node'])[1]
                c = commas(data, prev_end, start)
                if not c:
                    raise Problem(409, cfg.ERR_LIST_SEPARATOR)
                changes.extend([(start, end, b''), (c[-1], c[-1]+1, b'')])
            else:
                changes.append((start, end, b''))
        else:
            if not payload:
                raise Problem(400, cfg.ERR_NO_FIELDS)
            if 'login' in payload:
                new = login_value(payload['login'])
                if new != name and new in entries:
                    raise Problem(409, cfg.ERR_CHANNEL_EXISTS)
                a, b = bounds(lines, node.args[0])
                changes.append((a, b, json.dumps(new).encode()))
            wanted = {k: v for k, v in payload.items() if k in OPTIONS}
            if wanted:
                st = item['settings_node']
                if st is None:
                    # Older run.py files may omit settings entirely. Add one
                    # keyword to the existing Streamer call instead of
                    # creating a second Streamer line or a duplicate channel.
                    call_end = bounds(lines, node)[1] - 1
                    args = [x for x in node.args]
                    keywords = [x for x in node.keywords]
                    if keywords:
                        last = bounds(lines, keywords[-1].value)[1]
                        if not commas(data, last, call_end):
                            changes.append((last, last, b','))
                    elif args:
                        last = bounds(lines, args[-1])[1]
                        if not commas(data, last, call_end):
                            changes.append((last, last, b','))
                    fields = ', '.join(f'{k}={v}' for k, v in wanted.items())
                    changes.append((call_end, call_end, (
                        ' settings=StreamerSettings(' + fields + ')'
                    ).encode()))
                elif (not isinstance(st, ast.Call)
                        or not ident(st.func, 'StreamerSettings')
                        or any(k.arg is None for k in st.keywords)):
                    raise Problem(409, cfg.ERR_UNSUPPORTED_SETTINGS)
                else:
                    kws = {k.arg: k for k in st.keywords}
                    missing = []
                    for k, v in wanted.items():
                        if k in kws:
                            old = kws[k].value
                            if (not isinstance(old, ast.Constant)
                                    or type(old.value) is not bool):
                                raise Problem(
                                    409, cfg.ERR_SETTING_NOT_BOOL.format(field=k)
                                )
                            a, b = bounds(lines, old)
                            changes.append((a, b, str(v).encode()))
                        else:
                            missing.append(f'{k}={v}')
                    if missing:
                        _, endst = bounds(lines, st)
                        pos = endst - 1
                        existing = (st.keywords[-1].value if st.keywords
                                    else (st.args[-1] if st.args else None))
                        if existing is not None:
                            last = bounds(lines, existing)[1]
                            if not commas(data, last, pos):
                                changes.append((last, last, b','))
                        # Keep the edit compact and avoid adding a stray
                        # standalone line inside StreamerSettings.
                        changes.append((pos, pos, (', '.join(missing)).encode()))
    for a, b, value in sorted(
            changes, key=lambda x: (x[0], len(x[2])), reverse=True
    ):
        data = data[:a] + value + data[b:]
    parse_config(data)
    return data


def config(action='list', name=None, payload=None, sync=True):
    # In-place write is required: miner bind-mounts this single file by inode.
    from app.services import miner
    if action == 'list':
        with miner.LOCK:
            with miner._file_lock(False) as f:
                try:
                    old = f.read()
                except OSError as e:
                    raise Problem(503, cfg.ERR_MINER_ACCESS) from e
                _, _, items = miner.parse_config(old)
                return [{'login': i['login'], 'settings': i['settings']}
                        for i in items]
    with miner._config_mutation(use_db=bool(sync)) as (mutation, old, c, storage):
        _, _, _items = miner.parse_config(old)
        new = miner.modify(old, action, name, payload)
        mutation.replace(new)
        if not sync:
            return {'ok': True, 'restart_required': True}
        if action == 'add':
            miner._apply_miner_watchlist(c, storage, payload['login'], True)
        elif action == 'delete':
            miner._apply_miner_watchlist(c, storage, name, False)
        elif action == 'edit':
            old_login = miner.login_value(name)
            new_login = miner.login_value((payload or {}).get('login', old_login))
            miner._apply_miner_watchlist(c, storage, old_login, True, new_login)
        return {'ok': True, 'restart_required': True}


def sync_miner():
    """Explicitly reconcile run.py with the canonical list table.

    Reading run.py alone (``config('list')``) never mutates the database; only
    this function and the background reconciler apply the miner/list invariant.
    Holds ``miner.LOCK`` and the shared run.py flock through the state update;
    cross-process callers serialize the cycle with ``profiles.lock()``.
    """
    from app.services import miner
    with miner.LOCK:
        with miner._file_lock(False) as f:
            try:
                _, _, items = miner.parse_config(f.read())
            except OSError:
                raise Problem(503, cfg.ERR_MINER_ACCESS)
            miner.sync_miner_state([i['login'] for i in items])
    return [{'login': i['login'], 'settings': i['settings']} for i in items]


def miner_contains(name):
    from app.services import miner
    name = miner.login_value(name)
    return any(x['login'] == name for x in miner.config())


def sync_interval(default=30):
    """MINER_SYNC_INTERVAL in seconds; invalid or non-positive values fall back to ``default``."""
    return runtime.miner_sync_interval(default)
