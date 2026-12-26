"""Safe in-place run.py editing and recovery journal helpers.

The miner bind-mounts ``run.py`` by inode. All writes therefore happen through
an already-open file descriptor (truncate + rewrite), never rename/replace.
Writes are fsynced and verified; failures restore the original bytes and a
failed restore is reported explicitly. Journal helpers use an atomic replace
+ directory fsync only for the private transient recovery copy.
"""
import base64
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager

from app import config as cfg
from app.domain.errors import Problem


def failure_cause(error):
    """Return the original DB error behind a mapped ``ERR_DB_ERROR``."""
    if (isinstance(error, Problem) and error.msg == cfg.ERR_DB_ERROR
            and hasattr(error, '__cause__')):
        import sqlite3
        if isinstance(error.__cause__, sqlite3.Error):
            return error.__cause__
    return error


def _rewrite(f, data):
    # In-place rewrite; never rename/replace (run.py is bind-mounted by inode).
    f.seek(0)
    f.write(data)
    f.truncate()
    f.flush()
    os.fsync(f.fileno())


def rewrite_inplace(f, data):
    """Rewrite an open file in place and fsync it."""
    _rewrite(f, data)


def restore_inplace(f, data, *, rewrite=None):
    """Rewrite ``data`` in place and verify the bytes read back match."""
    writer = _rewrite if rewrite is None else rewrite
    writer(f, data)
    f.seek(0)
    if f.read() != data:
        raise OSError('restore verification failed')


def restore_or_fail(f, data, original, *, restore=None, failure=None):
    """Restore ``data``; if restoration fails raise explicit 503 chained."""
    restore_fn = restore_inplace if restore is None else restore
    failure_fn = failure_cause if failure is None else failure
    try:
        restore_fn(f, data)
    except BaseException:
        raise Problem(503, cfg.ERR_FILE_ROLLBACK_FAILED) from failure_fn(original)


def write_inplace(f, old, new, *, rewrite=None, restore=None):
    """Rewrite an already-open file in place, fsync, verify, roll back.

    On re-read mismatch or OSError, restore ``old`` with the same sequence and
    re-raise the original error. If restoration cannot be verified, raise
    ``Problem(503, ERR_FILE_ROLLBACK_FAILED)`` chained from the original error.
    """
    writer = _rewrite if rewrite is None else rewrite
    restore_fn = restore_or_fail if restore is None else restore
    try:
        writer(f, new)
        f.seek(0)
        if f.read() != new:
            raise Problem(503, cfg.ERR_WRITE_VERIFICATION)
    except BaseException as original:
        restore_fn(f, old, original)
        raise


@contextmanager
def open_locked(path, exclusive=False):
    """Open ``path`` and hold a shared/exclusive flock for the block."""
    try:
        f = open(path, 'r+b' if exclusive else 'rb')
    except FileNotFoundError:
        raise Problem(503, cfg.ERR_MINER_NOT_MOUNTED)
    except OSError as e:
        raise Problem(503, cfg.ERR_MINER_ACCESS) from e
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        except OSError as e:
            raise Problem(503, cfg.ERR_MINER_ACCESS) from e
        try:
            yield f
        finally:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            f.close()
        except OSError:
            pass


class FileMutation:
    """Track an in-place config mutation and restore the old bytes on failure."""

    def __init__(self, f, old):
        self.f = f
        self.old = old
        self.written = False

    def _write_inplace(self, old, new):
        write_inplace(self.f, old, new)

    def replace(self, new):
        if new == self.old:
            return False
        try:
            self.f.seek(0)
            if self.f.read() != self.old:
                raise Problem(409, cfg.ERR_CHANGED_CONCURRENTLY)
            self._write_inplace(self.old, new)
        except Problem:
            raise
        except OSError as e:
            raise Problem(503, cfg.ERR_MINER_ACCESS) from e
        self.written = True
        return True


@contextmanager
def config_mutation(path, *, mutation_cls=FileMutation, restore_fn=None):
    """Exclusive-locked run.py mutation yielding ``(mutation, old)``.

    If the body fails after the file was written, the old bytes are restored
    in place. A failed restoration raises ``ERR_FILE_ROLLBACK_FAILED``.
    """
    with open_locked(path, exclusive=True) as f:
        try:
            old = f.read()
        except OSError as e:
            raise Problem(503, cfg.ERR_MINER_ACCESS) from e
        mutation = mutation_cls(f, old)
        try:
            yield mutation, old
        except BaseException as original:
            if mutation.written:
                restore = restore_or_fail if restore_fn is None else restore_fn
                restore(f, old, original)
                mutation.written = False
            raise


def parse_and_replace(mutation, new, parse):
    """Re-parse the modified bytes before writing them in place.

    ``parse`` is a caller-supplied validator that raises on invalid content.
    """
    parse(new)
    return mutation.replace(new)


def read_config(path):
    """Read run.py bytes under a shared lock, re-raising as ``Problem``."""
    with open_locked(path, exclusive=False) as f:
        try:
            return f.read()
        except OSError as e:
            raise Problem(503, cfg.ERR_MINER_ACCESS) from e


def encode_journal_bytes(data):
    """Encode raw file bytes for a JSON recovery journal."""
    return base64.b64encode(data).decode('ascii')


def decode_journal_bytes(raw):
    """Decode base64 file bytes from a recovery journal."""
    return base64.b64decode(raw, validate=True)


def _dir_sync(directory):
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def save_journal(path, payload):
    """Atomically persist a private transient recovery journal."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.journal-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as f:
            json.dump(payload, f, separators=(',', ':'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _dir_sync(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_journal(path):
    """Return the decoded journal payload, or ``None`` when absent."""
    if not os.path.exists(path):
        return None
    with open(path, encoding='utf8') as f:
        return json.load(f)


def clear_journal(path):
    """Remove a journal file (if present) and fsync its directory."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    _dir_sync(os.path.dirname(os.path.abspath(path)))
