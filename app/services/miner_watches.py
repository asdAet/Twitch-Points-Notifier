"""Miner watchlist invariant and reconciliation use cases.

A miner channel is always white-listed in the canonical list table. A channel
removed from run.py becomes black-listed and its channel data is purged. All
runtime bindings (``miner.LOCK``, ``miner.write_db`` ...) are resolved through
the compatibility facade so monkeypatching keeps working.
"""
import sys
import time

from app.domain.logins import login_value
from app.services.lists import set_watchlist_member


def _apply_miner_watchlist(c, storage, old_login, in_miner, new_login=None):
    """Apply the miner/list invariant inside the caller's DB transaction."""
    old_login = login_value(old_login)
    new_login = login_value(new_login) if new_login is not None else old_login
    if in_miner:
        if new_login != old_login:
            set_watchlist_member(c, storage, old_login, 'black')
        set_watchlist_member(c, storage, new_login, 'white')
        c.execute("INSERT OR IGNORE INTO miner_config_state(login) VALUES(?)",
                  (new_login,))
    else:
        set_watchlist_member(c, storage, old_login, 'black')


def sync_miner_watchlist(old_login, in_miner, new_login=None):
    """Apply the miner/list invariant in one SQLite transaction.

    A miner channel is always white-listed.  A channel removed from run.py is
    always black-listed.  A rename is treated as remove-old + add-new.
    """
    from app.services import miner
    with miner.write_db() as (c, storage):
        miner._apply_miner_watchlist(c, storage, old_login, in_miner, new_login)


def apply_miner_config_state(c, storage, logins):
    """Reconcile direct edits to run.py with the canonical list table."""
    current = {login_value(x) for x in logins}
    previous = {r['login'] for r in c.execute("SELECT login FROM miner_config_state")}
    for login in sorted(current):
        set_watchlist_member(c, storage, login, 'white')
    for login in sorted(previous - current):
        set_watchlist_member(c, storage, login, 'black')
    c.execute("DELETE FROM miner_config_state")
    c.executemany("INSERT INTO miner_config_state(login) VALUES(?)",
                  ((x,) for x in sorted(current)))


def sync_miner_state(logins):
    """Reconcile direct edits to run.py with the canonical list table."""
    from app.services import miner
    with miner.write_db() as (c, storage):
        miner.apply_miner_config_state(c, storage, logins)


def reconcile_once():
    """One reconciler pass: apply the miner/list invariant for direct run.py edits.

    Runs under the same profile lock as API mutations so a concurrent profile
    switch or recovery cannot interleave with the reconciliation transaction.
    """
    from app.services import miner, profiles
    with profiles.lock():
        profiles.recover()
        miner.sync_miner()


def reconciler_loop(interval=None):
    """Background reconciler: never dies on a transient error, never logs secrets."""
    from app.services import miner
    delay = miner.sync_interval() if interval is None else interval
    while True:
        try:
            miner.reconcile_once()
        except Exception as e:
            print(f'miner reconcile failed: {type(e).__name__}: {e}',
                  file=sys.stderr, flush=True)
        time.sleep(delay)
