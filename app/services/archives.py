"""Single archive confirmation, queue and auto-clean protocol.

HTTP, Telegram and the collector all use the same stored confirmation record
(``archive_confirmation``) with one lifetime, token check and snapshot check.
The facade in ``app.services.miner`` re-exports these functions. The facade is
imported lazily inside the operations so tests and callers that patch
``miner.DB``, ``miner.write_db``/``read_db`` or ``miner.DELETE_PROTOCOL`` keep
working without a module-level circular import.
"""
import json
import secrets
import time
from datetime import date, timedelta

from app import config as cfg
from app.domain.archives import (
    CONFIRMATION_KEY,
    CONFIRMATION_TTL_SECONDS,
    confirmation_active,
    confirmation_record,
    confirmation_valid,
    is_old_archive_entry,
    parse_archive_entries,
    parse_confirmation,
    validate_archive_entries,
)
from app.domain.errors import Problem

# Compatibility name used by the Telegram adapter and tests.
parse_entries = parse_archive_entries


def clear_confirmation(c, storage):
    storage.put(c, CONFIRMATION_KEY, '')


def archive_entries(c, storage):
    try:
        entries = json.loads(storage.get(c, 'archive_entries', '[]'))
    except (TypeError, ValueError):
        raise Problem(503, cfg.ERR_INVALID_ARCHIVE_METADATA)
    return validate_archive_entries(entries)


def read_confirmation(c, storage):
    return parse_confirmation(storage.get(c, CONFIRMATION_KEY, ''))


def store_confirmation(c, storage, entries, now=None):
    """Persist one confirmation snapshot and return its token."""
    token = secrets.token_hex(16)
    stamp = time.time() if now is None else now
    storage.put(c, CONFIRMATION_KEY, json.dumps(
        confirmation_record(token, entries, stamp)
    ))
    return token


def confirmed_entries(c, storage, token, now=None):
    """Return the confirmed entries when token, snapshot and TTL still match."""
    record = read_confirmation(c, storage)
    if record is None:
        return None
    entries = record.get('entries')
    if not isinstance(entries, list) or not entries:
        return None
    entries = validate_archive_entries(entries)
    current = archive_entries(c, storage)
    stamp = time.time() if now is None else now
    if not confirmation_valid(record, token, current, stamp):
        return None
    return entries


def prepare_confirmation(c, storage, now=None):
    """Store a confirmation for the current archive snapshot, if any."""
    entries = parse_archive_entries(storage.get(c, 'archive_entries', '[]'))
    if not entries:
        clear_confirmation(c, storage)
        return None
    return store_confirmation(c, storage, entries, now)


def queue_deletion(c, storage, entries, result):
    """Queue confirmed entries unless another deletion is already pending."""
    if storage.get(c, 'delete_requested', '0') == '1':
        return False
    storage.put(c, 'archive_delete_payload', json.dumps(entries))
    storage.put(c, 'delete_request_token', secrets.token_hex(16))
    storage.put(c, 'delete_requested', '1')
    storage.put(c, 'delete_result', result)
    clear_confirmation(c, storage)
    return True


def confirm_and_queue(c, storage, token, result, now=None):
    """Validate one confirmation and queue it.

    Returns ``(status, entries)`` where status is ``'queued'``, ``'pending'``
    or ``'invalid'``. Corrupt archive metadata still raises ``Problem(503)``
    from ``confirmed_entries``.
    """
    entries = confirmed_entries(c, storage, token, now)
    if entries is None:
        return 'invalid', None
    if not queue_deletion(c, storage, entries, result):
        return 'pending', None
    return 'queued', entries


def finish_deletion(c, storage, payload, token, result):
    """Record the outcome only for the request that actually ran."""
    if storage.get(c, 'delete_requested', '0') != '1':
        return False
    if storage.get(c, 'delete_request_token', '') != token:
        return False
    if storage.get(c, 'archive_delete_payload', '[]') != payload:
        return False
    storage.put(c, 'delete_requested', '0')
    storage.put(c, 'archive_delete_payload', '[]')
    storage.put(c, 'delete_result', result)
    storage.put(c, 'refresh_request', time.time_ns())
    storage.put(c, 'delete_request_token', '')
    return True


def maybe_queue_auto_delete(storage, retention_days, *, now=None, today=None):
    """Queue old dated archives in one transaction unless anything blocks it."""
    if retention_days < 1:
        return False
    stamp = time.time() if now is None else now
    day = date.today() if today is None else today
    with storage.tx() as c:
        if storage.get(c, 'delete_requested', '0') == '1':
            return False
        try:
            next_at = float(storage.get(c, 'auto_delete_next_at', '0') or 0)
        except (TypeError, ValueError, OverflowError):
            next_at = 0
        if next_at > stamp:
            return False
        if confirmation_active(
            storage.get(c, CONFIRMATION_KEY, ''), stamp
        ):
            return False
        if storage.get(c, 'source_status') != 'ok':
            return False
        try:
            entries = json.loads(storage.get(c, 'archive_entries', '[]'))
        except (TypeError, ValueError):
            return False
        if not isinstance(entries, list) or not entries:
            return False
        cutoff = day - timedelta(days=retention_days)
        old = [
            entry for entry in entries
            if is_old_archive_entry(entry, cutoff)
        ]
        if not old:
            return False
        if not queue_deletion(
            c, storage, old,
            cfg.AUTO_DELETE_REQUESTED.format(count=len(old)),
        ):
            return False
        storage.put(c, 'auto_delete_next_at', str(
            stamp + cfg.AUTO_DELETE_INTERVAL_SECONDS
        ))
    return True


def archives_prepare():
    # Only request deletion from a collector that supports the confirmed protocol.
    from app.services import miner
    if miner.DELETE_PROTOCOL < 2:
        raise Problem(409, cfg.ERR_DYNAMIC_DELETE_UNSUPPORTED)
    with miner.write_db() as (c, storage):
        if storage.get(c, 'source_status') != 'ok':
            raise Problem(409, cfg.ERR_REFRESH_BEFORE_DELETE)
        entries = archive_entries(c, storage)
        if not entries:
            raise Problem(404, cfg.ERR_NO_ARCHIVES)
        token = store_confirmation(c, storage, entries)
        return {
            'token': token,
            'expires_in_seconds': CONFIRMATION_TTL_SECONDS,
            'archives': [{'name': x['name'], 'size': x['size']} for x in entries],
        }


def archives_delete(payload):
    if (not isinstance(payload, dict) or set(payload) != {'token'}
            or not isinstance(payload['token'], str)):
        raise Problem(400, cfg.ERR_EXPECTED_TOKEN)
    from app.services import miner
    with miner.write_db() as (c, storage):
        status, entries = confirm_and_queue(
            c, storage, payload['token'], cfg.DELETE_REQUESTED_VIA_API
        )
        if status == 'invalid':
            raise Problem(409, cfg.ERR_CONFIRMATION_INVALID)
        if status == 'pending':
            raise Problem(409, cfg.ERR_DELETE_PENDING)
        return {'ok': True, 'status': 'queued', 'count': len(entries)}



def archives_list():
    from app.services import miner
    with miner.read_db() as (c, storage):
        entries = archive_entries(c, storage)
        return {
            'archives': [{'name': x['name'], 'size': x['size']} for x in entries],
            'delete_requested':
                storage.get(c, 'delete_requested', '0') == '1',
            'delete_result': storage.get(c, 'delete_result'),
        }


__all__ = [
    'CONFIRMATION_KEY', 'CONFIRMATION_TTL_SECONDS', 'archive_entries',
    'archives_delete', 'archives_list', 'archives_prepare',
    'clear_confirmation', 'confirm_and_queue', 'confirmed_entries',
    'confirmation_active', 'confirmation_valid', 'finish_deletion',
    'maybe_queue_auto_delete', 'parse_entries', 'prepare_confirmation',
    'queue_deletion', 'read_confirmation', 'store_confirmation',
    'validate_archive_entries',
]
