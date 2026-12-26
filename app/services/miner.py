"""Compatibility facade for the split miner services.

Public names and monkeypatch points from the original monolithic module stay
here. Runtime bindings (``CONFIG``, ``DB``, ``LOCK`` ...) live in this module
and are resolved lazily by the split services through ``app.services.miner``.
"""
import os
import sqlite3
import subprocess
import threading
from contextlib import contextmanager

from app import config as cfg
from app import runtime
from app.domain.errors import Problem
from app.domain.logins import (
    LOGIN,
    OPERATION_ID,
    list_value,
    login_value,
    operation_id_value,
)
from app.infrastructure import run_file
from app.infrastructure.miner_scripts import (
    DELETE_PROTOCOL,
    LOG_PATH,
    valid_archive_entry,
)
from app.infrastructure.storage import Storage
from app.services import (
    lists as _lists,
    miner_config as _miner_config,
    miner_diagnostics as _miner_diagnostics,
    miner_watches as _miner_watches,
)

CONFIG = runtime.miner_config()
DB = runtime.bot_db()
MINER = runtime.miner_container()
OPTIONS = _miner_config.OPTIONS
LOCK = threading.Lock()
OPERATIONS_RETENTION_SECONDS = _lists.OPERATIONS_RETENTION_SECONDS
FILE_LOG = _miner_diagnostics.FILE_LOG


def _rewrite(f, data):
    # In-place rewrite; never rename/replace (run.py is bind-mounted by inode).
    return run_file._rewrite(f, data)


def _restore_inplace(f, data):
    return run_file.restore_inplace(f, data, rewrite=_rewrite)


def failure_cause(error):
    """The original DB error behind a mapped ERR_DB_ERROR, if present."""
    return run_file.failure_cause(error)


def restore_inplace(f, data, original):
    return run_file.restore_or_fail(
        f, data, original, restore=_restore_inplace, failure=failure_cause
    )


def write_inplace(f, old, new):
    """Rewrite an already-open file in place, fsync, verify, roll back on failure.

    On re-read mismatch or OSError, restore ``old`` with the same sequence and
    re-raise the original error. If restoration cannot be verified, raise
    ``Problem(503, ERR_FILE_ROLLBACK_FAILED)`` chained from the original error.
    """
    return run_file.write_inplace(
        f, old, new, rewrite=_rewrite, restore=restore_inplace
    )


# Pure config helpers are re-exported as module attributes so patching
# ``miner.parse_config`` / ``miner.modify`` remains visible to callers.
offset = _miner_config.offset
bounds = _miner_config.bounds
ident = _miner_config.ident
parse_config = _miner_config.parse_config
commas = _miner_config.commas
modify = _miner_config.modify
safe_int = _miner_diagnostics.safe_int


def _file_lock(exclusive):
    return run_file.open_locked(CONFIG, exclusive)


class _FileMutation(run_file.FileMutation):
    def _write_inplace(self, old, new):
        write_inplace(self.f, old, new)


@contextmanager
def _config_mutation(use_db=True):
    """Lock order: LOCK -> run.py flock -> DB transaction.

    Yields ``(mutation, old, connection, storage)``. If the body, the file
    write or the DB commit fails, the old bytes are restored in place; a
    failed restore raises ``Problem(503, ERR_FILE_ROLLBACK_FAILED)`` chained
    from the original error.
    """
    with LOCK:
        with run_file.config_mutation(
            CONFIG, mutation_cls=_FileMutation, restore_fn=restore_inplace
        ) as (mutation, old):
            if use_db:
                with write_db() as (c, storage):
                    yield mutation, old, c, storage
            else:
                yield mutation, old, None, None


@contextmanager
def write_db():
    # Same schema, locks, queue and evaluation used by the Telegram bot.
    if not os.path.isfile(DB):
        raise Problem(503, cfg.ERR_DB_UNAVAILABLE)
    try:
        with Storage.open_tx(DB) as c:
            yield c, Storage
    except sqlite3.Error as e:
        raise Problem(503, cfg.ERR_DB_ERROR) from e


@contextmanager
def read_db():
    # Read-only connection for GET routes: no write lock, no schema changes.
    if not os.path.isfile(DB):
        raise Problem(503, cfg.ERR_DB_UNAVAILABLE)
    try:
        with Storage.open_read(DB) as c:
            yield c, Storage
    except sqlite3.Error as e:
        raise Problem(503, cfg.ERR_DB_UNAVAILABLE) from e


def config(action='list', name=None, payload=None, sync=True):
    return _miner_config.config(action, name, payload, sync)


def snapshots(login=None):
    return _miner_diagnostics.snapshots(login)


def diagnostics():
    return _miner_diagnostics.diagnostics()


def online_status():
    return _miner_diagnostics.online_status()


def read_bounded(stream, limit, deadline):
    return _miner_diagnostics.read_bounded(stream, limit, deadline)


def docker(*args, logs=False, limit=cfg.DOCKER_OUTPUT_LIMIT):
    return _miner_diagnostics.docker(*args, logs=logs, limit=limit)


def _apply_miner_watchlist(c, storage, old_login, in_miner, new_login=None):
    return _miner_watches._apply_miner_watchlist(
        c, storage, old_login, in_miner, new_login
    )


def sync_miner_watchlist(old_login, in_miner, new_login=None):
    return _miner_watches.sync_miner_watchlist(old_login, in_miner, new_login)


def apply_miner_config_state(c, storage, logins):
    return _miner_watches.apply_miner_config_state(c, storage, logins)


def sync_miner_state(logins):
    return _miner_watches.sync_miner_state(logins)


def sync_miner():
    return _miner_config.sync_miner()


def miner_contains(name):
    return _miner_config.miner_contains(name)


def sync_interval(default=30):
    return _miner_config.sync_interval(default)


def reconcile_once():
    return _miner_watches.reconcile_once()


def reconciler_loop(interval=None):
    return _miner_watches.reconciler_loop(interval)


def lists_get():
    return _lists.lists_get()


def white_dates_get():
    return _lists.white_dates_get()


def white_dates_import(payload):
    return _lists.white_dates_import(payload)


def prune_operations(c, keep_ids, now):
    return _lists.prune_operations(c, keep_ids, now)


def lists_put(name, payload):
    return _lists.lists_put(name, payload)


def _validated_batch(payload):
    return _lists._validated_batch(payload)


def _config_without_logins(data, logins):
    return _lists._config_without_logins(data, logins)


def _apply_batch_operations(c, storage, operations):
    return _lists._apply_batch_operations(c, storage, operations)


def lists_batch(payload):
    return _lists.lists_batch(payload)


def lists_import(payload):
    return _lists.lists_import(payload)


# Global channel settings and watch mutations are owned by app.services.settings.
def find_channel(c, name):
    from app.services import settings as _settings
    return _settings.find_channel(c, name)


def watches_update(name, reward_id, enabled):
    from app.services import settings as _settings
    return _settings.watches_update(name, reward_id, enabled)


def clear_watches(name):
    from app.services import settings as _settings
    return _settings.clear_watches(name)


def channel_options(name, payload=None):
    from app.services import settings as _settings
    return _settings.channel_options(name, payload)


def settings(payload=None):
    from app.services import settings as _settings
    return _settings.settings(payload)


def refresh():
    from app.services import settings as _settings
    return _settings.refresh()


# Archive confirmation/queue/listing is owned by app.services.archives.
def validate_archive_entries(entries):
    from app.services import archives as _archives
    return _archives.validate_archive_entries(entries)


def archive_entries(c, storage):
    from app.services import archives as _archives
    return _archives.archive_entries(c, storage)


def archives_prepare():
    from app.services import archives as _archives
    return _archives.archives_prepare()


def archives_delete(payload):
    from app.services import archives as _archives
    return _archives.archives_delete(payload)


def archives_list():
    from app.services import archives as _archives
    return _archives.archives_list()
