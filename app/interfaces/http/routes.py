"""Declarative route registry and handlers for the local, API-key protected HTTP API.

Each route records its method, path pattern and path params, handler, profile
policy (X-Profile-Id must match the active profile), lock policy
(``profiles.lock()`` + ``profiles.recover()``), body limit and whether it may
be used as an item of the generic ``/v1/batch`` route.  Direct requests and
batch items go through the same ``handle_route`` pipeline in this order:
route match -> profile check -> body read/limit -> handler.
"""
import json
import sys
import traceback
from dataclasses import dataclass
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

from app import config as cfg
from app.services import miner as service

Problem = service.Problem
PROFILE_MISMATCH_MSG = cfg.PROFILE_MISMATCH_MSG
BATCH_METHODS = frozenset(('GET', 'POST', 'PUT', 'PATCH', 'DELETE'))
BATCH_REQUEST_ID_MAX = 128
PROFILE_ID_MAX = 2 ** 63 - 1


def _profiles():
    # Imported lazily so dispatch can enforce auth before touching profiles.
    from app.services import profiles
    return profiles


def profile_matches(active, header):
    """Stale-tab check: bootstrap (no active profile) always matches; otherwise header must equal str(active)."""
    return active is None or header == str(active)


def parse_bounded_int(raw, minimum, maximum, message):
    """Parse an ASCII decimal string without hitting Python's int digit limit."""
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit():
        raise Problem(400, message)
    normalized = raw.lstrip('0') or '0'
    max_text = str(maximum)
    if len(normalized) > len(max_text) or (
            len(normalized) == len(max_text) and normalized > max_text):
        raise Problem(400, message)
    value = int(normalized)
    if value < minimum:
        raise Problem(400, message)
    return value


def parse_profile_id(raw):
    return parse_bounded_int(raw, 0, PROFILE_ID_MAX, cfg.ERR_INVALID_PROFILE)


@dataclass(frozen=True)
class Route:
    name: str
    method: str
    pattern: str
    handler: Callable
    requires_profile: bool = False
    needs_lock: bool = True
    max_body: int = cfg.API_BODY_LIMIT
    allow_in_batch: bool = True
    reads_body: bool = False


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def profiles_status(handler, params, body, query):
    profiles = _profiles()
    return 200, {
        'active': profiles.active_id(),
        'date_migration_open': profiles.dates_migration_open(),
    }


def profiles_list(handler, params, body, query):
    return 200, _profiles().list_profiles()


def profiles_create(handler, params, body, query):
    if set(body) != {'name'}:
        raise Problem(400, cfg.ERR_PROFILE_NAME_REQUIRED)
    return 201, _profiles().create(body['name'])


def profile_activate(handler, params, body, query):
    pid = parse_profile_id(params['pid'])
    return 200, _profiles().switch(pid)


def profile_rename(handler, params, body, query):
    pid = parse_profile_id(params['pid'])
    if set(body) != {'name'}:
        raise Problem(400, cfg.ERR_PROFILE_NAME_REQUIRED)
    return 200, _profiles().rename(pid, body['name'])


def profile_delete(handler, params, body, query):
    pid = parse_profile_id(params['pid'])
    return 200, _profiles().delete(pid)


def lists_get(handler, params, body, query):
    profiles = _profiles()
    return 200, {
        **service.lists_get(),
        'active': profiles.active_id(),
        'white_meta': service.white_dates_get(),
    }


def white_dates_get(handler, params, body, query):
    return 200, service.white_dates_get()


def white_dates_import(handler, params, body, query):
    return 200, service.white_dates_import(body)


def lists_batch(handler, params, body, query):
    return 200, service.lists_batch(body)


def lists_import(handler, params, body, query):
    return 200, service.lists_import(body)


def lists_put(handler, params, body, query):
    return 200, service.lists_put(params['login'], body)


def online_status(handler, params, body, query):
    return 200, service.online_status()


def channels_list(handler, params, body, query):
    return 200, {'channels': service.config()}


def channels_add(handler, params, body, query):
    return 201, service.config('add', payload=body)


def channel_get(handler, params, body, query):
    name = service.login_value(params['name'])
    matches = [x for x in service.config() if x['login'] == name]
    if not matches:
        raise Problem(404, cfg.ERR_CHANNEL_NOT_FOUND)
    data = service.snapshots(name)
    return 200, {'channel': matches[0], 'snapshot': data[0] if data else None}


def channel_edit(handler, params, body, query):
    return 200, service.config('edit', params['name'], body)


def channel_delete(handler, params, body, query):
    return 200, service.config('delete', params['name'])


def channel_notifications_get(handler, params, body, query):
    return 200, service.channel_options(params['name'])


def channel_notifications_patch(handler, params, body, query):
    return 200, service.channel_options(params['name'], body)


def snapshots_get(handler, params, body, query):
    return 200, {'channels': service.snapshots()}


def archives_list(handler, params, body, query):
    return 200, service.archives_list()


def archives_prepare(handler, params, body, query):
    return 200, service.archives_prepare()


def archives_delete(handler, params, body, query):
    return 202, service.archives_delete(body)


def settings_get(handler, params, body, query):
    return 200, service.settings()


def settings_patch(handler, params, body, query):
    return 200, service.settings(body)


def refresh(handler, params, body, query):
    return 202, service.refresh()


def diagnostics(handler, params, body, query):
    return 200, service.diagnostics()


def watches_get(handler, params, body, query):
    data = service.snapshots()
    channels = []
    for item in data:
        tracked = [r for r in item['rewards'] if r['tracked']]
        if tracked:
            channels.append({
                'id': item['id'],
                'login': item['login'],
                'alerts': item['alerts'],
                'rewards': tracked,
            })
    return 200, {'channels': channels}


def watch_put(handler, params, body, query):
    if set(body) != {'enabled'}:
        raise Problem(400, cfg.ERR_EXPECTED_ENABLED)
    return 200, service.watches_update(
        params['name'], params['reward_id'], body['enabled']
    )


def watch_delete(handler, params, body, query):
    return 200, service.watches_update(
        params['name'], params['reward_id'], False
    )


def watches_clear(handler, params, body, query):
    return 200, service.clear_watches(params['name'])


def miner_restart(handler, params, body, query):
    service.docker('restart', '--time', '20', service.MINER)
    return 200, {'ok': True}


def miner_logs(handler, params, body, query):
    lines_raw = query.get('lines', ['100'])
    lines_message = cfg.ERR_LINES_RANGE.format(max=cfg.LINES_MAX)
    if len(lines_raw) != 1:
        raise Problem(400, lines_message)
    lines = parse_bounded_int(lines_raw[0], 1, cfg.LINES_MAX, lines_message)
    sources = query.get('source', ['docker'])
    if len(sources) != 1 or sources[0] not in ('docker', 'file'):
        raise Problem(400, cfg.ERR_LOG_SOURCE)
    # Logs may contain secrets. Access is only through the API key.
    if sources[0] == 'file':
        try:
            raw = service.docker(
                'exec', service.MINER, 'python', '-c', service.FILE_LOG, str(lines)
            )
            result = json.loads(raw)
        except (ValueError, TypeError):
            raise Problem(503, cfg.ERR_INVALID_LOG_RESPONSE)
        if (type(result) is not dict
                or set(result) != {'logs', 'truncated'}
                or not isinstance(result['logs'], str)
                or type(result['truncated']) is not bool):
            raise Problem(503, cfg.ERR_INVALID_LOG_RESPONSE)
        return 200, {
            'source': 'file',
            'lines': lines,
            'logs': result['logs'],
            'truncated': result['truncated'],
        }
    logs = service.docker(
        'logs', '--tail', str(lines), service.MINER, logs=True
    )
    if not isinstance(logs, str):
        raise Problem(503, cfg.ERR_INVALID_LOG_RESPONSE)
    return 200, {'source': 'docker', 'lines': lines, 'logs': logs}


def batch(handler, params, body, query):
    requests = validate_batch_requests(body)
    results = []
    for req in requests:
        item_payload = req['body']

        def item_body(max_size=cfg.API_BODY_LIMIT, body=item_payload):
            if body is None:
                raise Problem(400, cfg.ERR_JSON_BODY)
            try:
                encoded = json.dumps(
                    body, ensure_ascii=False, separators=(',', ':')
                ).encode('utf-8')
            except (TypeError, ValueError):
                raise Problem(400, cfg.ERR_INVALID_JSON)
            if len(encoded) > max_size:
                raise Problem(400, cfg.ERR_JSON_BODY)
            return body

        try:
            status, data = handle_route(
                handler, req['method'], req['path'], item_body
            )
        except Problem as e:
            results.append({
                'id': req['id'], 'status': e.status, 'body': {'error': e.msg},
            })
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            results.append({
                'id': req['id'], 'status': 500,
                'body': {'error': cfg.ERR_INTERNAL.format(
                    error_type=type(e).__name__
                )},
            })
        else:
            results.append({
                'id': req['id'], 'status': status, 'body': data,
            })
    return 200, {'results': results}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_BATCH_LIMIT = cfg.API_BATCH_BODY_LIMIT

ROUTES = (
    # Profiles
    Route('profiles.status', 'GET', '/v1/profiles/status', profiles_status),
    Route('profiles.list', 'GET', '/v1/profiles', profiles_list),
    Route('profiles.create', 'POST', '/v1/profiles', profiles_create,
          requires_profile=True, reads_body=True),
    Route('profiles.activate', 'POST', '/v1/profiles/<pid>/activate',
          profile_activate, requires_profile=True),
    Route('profiles.rename', 'PATCH', '/v1/profiles/<pid>', profile_rename,
          requires_profile=True, reads_body=True),
    Route('profiles.delete', 'DELETE', '/v1/profiles/<pid>', profile_delete,
          requires_profile=True),
    # Lists
    Route('lists.get', 'GET', '/v1/lists', lists_get),
    Route('lists.white_dates.get', 'GET', '/v1/lists/white-dates',
          white_dates_get, max_body=_BATCH_LIMIT),
    Route('lists.white_dates.import', 'POST', '/v1/lists/white-dates',
          white_dates_import, requires_profile=True, max_body=_BATCH_LIMIT,
          reads_body=True),
    Route('lists.batch', 'POST', '/v1/lists/batch', lists_batch,
          requires_profile=True, max_body=_BATCH_LIMIT, allow_in_batch=False,
          reads_body=True),
    Route('lists.import', 'POST', '/v1/lists/import', lists_import,
          requires_profile=True, max_body=_BATCH_LIMIT, reads_body=True),
    Route('lists.put', 'PUT', '/v1/lists/<login>', lists_put,
          requires_profile=True, reads_body=True),
    # Channels
    Route('channels.list', 'GET', '/v1/channels', channels_list),
    Route('channels.add', 'POST', '/v1/channels', channels_add,
          requires_profile=True, reads_body=True),
    Route('channels.get', 'GET', '/v1/channels/<name>', channel_get),
    Route('channels.edit', 'PATCH', '/v1/channels/<name>', channel_edit,
          requires_profile=True, reads_body=True),
    Route('channels.delete', 'DELETE', '/v1/channels/<name>', channel_delete,
          requires_profile=True),
    Route('channels.notifications.get', 'GET',
          '/v1/channels/<name>/notifications', channel_notifications_get,
          requires_profile=True),
    Route('channels.notifications.patch', 'PATCH',
          '/v1/channels/<name>/notifications', channel_notifications_patch,
          requires_profile=True, reads_body=True),
    # Snapshots / archives / settings / diagnostics
    Route('online.get', 'GET', '/v1/online', online_status,
          needs_lock=False),
    Route('snapshots.get', 'GET', '/v1/snapshots', snapshots_get,
          needs_lock=False),
    Route('archives.list', 'GET', '/v1/archives', archives_list,
          needs_lock=False),
    Route('archives.prepare', 'POST', '/v1/archives/prepare',
          archives_prepare),
    Route('archives.delete', 'POST', '/v1/archives/delete', archives_delete,
          reads_body=True),
    Route('settings.get', 'GET', '/v1/settings', settings_get,
          needs_lock=False),
    Route('settings.patch', 'PATCH', '/v1/settings', settings_patch,
          reads_body=True),
    Route('refresh.post', 'POST', '/v1/refresh', refresh),
    Route('diagnostics.get', 'GET', '/v1/diagnostics', diagnostics,
          needs_lock=False),
    # Watches
    Route('watches.get', 'GET', '/v1/watches', watches_get,
          needs_lock=False),
    Route('watches.put', 'PUT', '/v1/watches/<name>/<reward_id>', watch_put,
          requires_profile=True, reads_body=True),
    Route('watches.delete', 'DELETE', '/v1/watches/<name>/<reward_id>',
          watch_delete, requires_profile=True),
    Route('watches.clear', 'DELETE', '/v1/watches/<name>', watches_clear,
          requires_profile=True),
    # Miner
    Route('miner.restart', 'POST', '/v1/miner/restart', miner_restart,
          needs_lock=False),
    Route('miner.logs', 'GET', '/v1/miner/logs', miner_logs,
          needs_lock=False),
    # Generic batch executes other routes under its own lock/recover.
    Route('batch.post', 'POST', '/v1/batch', batch,
          max_body=_BATCH_LIMIT, allow_in_batch=False, reads_body=True),
)

NEEDS_LOCK_READS = frozenset(
    (route.method, route.pattern)
    for route in ROUTES
    if not route.needs_lock and '<' not in route.pattern
)
BATCH_FORBIDDEN_PARTS = frozenset(
    tuple(route.pattern.strip('/').split('/'))
    for route in ROUTES
    if not route.allow_in_batch and '<' not in route.pattern
)


# ---------------------------------------------------------------------------
# Matching and validation
# ---------------------------------------------------------------------------

def _unquote_parts(path):
    return [unquote(x) for x in path.strip('/').split('/')]


def match_route(method, parts):
    """Return ``(route, params)`` for the first matching method/path, else None."""
    for route in ROUTES:
        if route.method != method:
            continue
        pattern_parts = route.pattern.strip('/').split('/')
        if len(pattern_parts) != len(parts):
            continue
        params = {}
        for expected, actual in zip(pattern_parts, parts):
            if expected.startswith('<') and expected.endswith('>'):
                params[expected[1:-1]] = actual
            elif expected != actual:
                break
        else:
            return route, params
    return None


def needs_profile_lock(method, parts):
    """True unless the matched/allowlisted route explicitly skips lock/recover."""
    path = '/' + '/'.join(parts)
    return (method, path) not in NEEDS_LOCK_READS


def validate_batch_requests(payload):
    """Validate all generic batch items before any of them runs."""
    if not isinstance(payload, dict) or set(payload) != {'requests'}:
        raise Problem(400, cfg.ERR_BATCH_REQUESTS)
    raw = payload['requests']
    if not isinstance(raw, list) or not 1 <= len(raw) <= cfg.BATCH_REQUESTS_MAX:
        raise Problem(400, cfg.ERR_BATCH_REQUESTS)
    requests = []
    seen_ids = set()
    for item in raw:
        if not isinstance(item, dict):
            raise Problem(400, cfg.ERR_BATCH_REQUEST)
        keys = set(item)
        if not {'id', 'method', 'path'} <= keys <= {'id', 'method', 'path', 'body'}:
            raise Problem(400, cfg.ERR_BATCH_REQUEST)
        rid = item['id']
        if (not isinstance(rid, str) or not 1 <= len(rid) <= BATCH_REQUEST_ID_MAX):
            raise Problem(400, cfg.ERR_BATCH_REQUEST)
        if rid in seen_ids:
            raise Problem(400, cfg.ERR_BATCH_DUPLICATE_REQUEST_IDS)
        seen_ids.add(rid)
        method = item['method']
        if not isinstance(method, str) or method not in BATCH_METHODS:
            raise Problem(400, cfg.ERR_BATCH_METHOD)
        path = item['path']
        if not isinstance(path, str) or not path.startswith('/v1/'):
            raise Problem(400, cfg.ERR_BATCH_PATH)
        u = urlsplit(path)
        if u.scheme or u.netloc or u.fragment:
            raise Problem(400, cfg.ERR_BATCH_PATH)
        parts = _unquote_parts(u.path)
        if tuple(parts) in BATCH_FORBIDDEN_PARTS:
            raise Problem(400, cfg.ERR_BATCH_PATH)
        if 'body' in item:
            body = item['body']
            if not isinstance(body, dict):
                raise Problem(400, cfg.ERR_BATCH_BODY)
        else:
            body = None
        requests.append({
            'id': rid, 'method': method, 'path': path, 'body': body,
        })
    return requests


def handle_route(handler, method, path, body_reader):
    """Route one request: match -> profile check -> body read/limit -> handler."""
    u = urlsplit(path)
    parts = _unquote_parts(u.path)
    matched = match_route(method, parts)
    if matched is None:
        raise Problem(404, cfg.ERR_ENDPOINT_NOT_FOUND)
    route, params = matched
    if 'pid' in params:
        parse_profile_id(params['pid'])
    if route.requires_profile:
        profiles = _profiles()
        headers = getattr(handler, 'headers', {}) or {}
        if not profile_matches(
                profiles.active_id(), headers.get('X-Profile-Id')):
            raise Problem(409, PROFILE_MISMATCH_MSG)
    body = None
    if route.reads_body:
        if body_reader is None:
            raise Problem(400, cfg.ERR_JSON_BODY)
        body = body_reader(route.max_body)
        if not isinstance(body, dict):
            raise Problem(400, cfg.ERR_EXPECTED_OBJECT)
    query = parse_qs(u.query, keep_blank_values=True)
    return route.handler(handler, params, body, query)
