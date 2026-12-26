"""Pure miner log archive format and confirmation contract."""
import hmac
import json
import re
from datetime import date

from app import config as cfg
from app.domain.errors import Problem

# Dated archives are the only deletion candidates; the active .log never matches.
ARCHIVE_NAME = r'[A-Za-z0-9_.-]+\.log\.\d{4}-\d{2}-\d{2}'
ARCHIVE_NAME_RE = re.compile(ARCHIVE_NAME)
DELETE_PROTOCOL = 2
IDENTITY_KEYS = ('dev', 'ino', 'mtime', 'size')

# One confirmation record (token + expiry + entry snapshot) for every adapter.
CONFIRMATION_KEY = 'archive_confirmation'
CONFIRMATION_TTL_SECONDS = cfg.ARCHIVE_CONFIRM_TTL_SECONDS


def is_archive_name(name):
    return isinstance(name, str) and ARCHIVE_NAME_RE.fullmatch(name) is not None


def archive_date(name):
    """Parse the trailing YYYY-MM-DD date from a valid archive name."""
    if not is_archive_name(name):
        return None
    try:
        return date.fromisoformat(name[-10:])
    except ValueError:
        return None


def valid_archive_entry(entry, *, require_date=False):
    """Shared archive entry shape/name/identity validation."""
    if not isinstance(entry, dict):
        return False
    name = entry.get('name')
    if not is_archive_name(name):
        return False
    if any(type(entry.get(k)) is not int or entry[k] < 0
           for k in IDENTITY_KEYS):
        return False
    if require_date and archive_date(name) is None:
        return False
    return True


def is_old_archive_entry(entry, cutoff):
    """True when a valid dated archive is strictly older than ``cutoff``."""
    if not valid_archive_entry(entry, require_date=True):
        return False
    parsed = archive_date(entry['name'])
    return parsed is not None and parsed < cutoff


def validate_archive_entries(entries):
    if not isinstance(entries, list) or any(
            not valid_archive_entry(entry) for entry in entries):
        raise Problem(503, cfg.ERR_INVALID_ARCHIVE_METADATA)
    return entries


def parse_archive_entries(raw):
    """Return a validated archive list, or ``[]`` for absent/corrupt data."""
    try:
        return validate_archive_entries(json.loads(raw))
    except (TypeError, ValueError, Problem):
        return []


def confirmation_record(token, entries, now,
                        ttl=CONFIRMATION_TTL_SECONDS):
    """Build the persisted confirmation snapshot for one archive list."""
    return {'token': token, 'expires': now + ttl, 'entries': entries}


def parse_confirmation(raw):
    """Return the stored confirmation dict, or ``None`` for invalid data."""
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def confirmation_active(raw, now):
    """Whether a stored confirmation is still pending and unexpired."""
    record = parse_confirmation(raw)
    if record is None:
        return False
    token = record.get('token')
    expires = record.get('expires')
    entries = record.get('entries')
    if not isinstance(token, str) or not token:
        return False
    if not isinstance(entries, list) or not entries:
        return False
    if (not isinstance(expires, (int, float))
            or isinstance(expires, bool)):
        return False
    try:
        return expires > now
    except TypeError:
        return False


def confirmation_valid(record, token, current, now,
                       ttl=CONFIRMATION_TTL_SECONDS):
    """True only for the token, snapshot and expiry that were stored together."""
    if not isinstance(record, dict):
        return False
    if not isinstance(token, str) or not token:
        return False
    expected = record.get('token')
    if not isinstance(expected, str) or not expected:
        return False
    if not hmac.compare_digest(token.encode(), expected.encode()):
        return False
    entries = record.get('entries')
    if not isinstance(entries, list) or not entries:
        return False
    if not isinstance(current, list) or current != entries:
        return False
    expires = record.get('expires')
    if not isinstance(expires, (int, float)) or isinstance(expires, bool):
        return False
    try:
        remaining = expires - now
    except TypeError:
        return False
    return 0 <= remaining <= ttl
