"""Shared process lifecycle helpers for bootstrap entrypoints.

Signal handlers only change state (or raise ``SystemExit`` in the launcher);
child termination, bounded waits and escalation to ``kill`` live here so the
launcher and supervisor apply the same cleanup semantics.
"""
import os
import signal
import subprocess
from contextlib import contextmanager


def set_private_umask():
    """Create files created by child processes as owner-only."""
    os.umask(0o077)


class StopState:
    """Callable signal handler that records a cooperative stop request."""

    def __init__(self):
        self.stopping = False

    def handle(self, signum, frame):
        self.stopping = True


def install_stop_signals(handler):
    """Install ``handler`` for graceful supervisor shutdown signals."""
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handler)


def terminate_children(children, timeout):
    """Terminate live children, wait up to ``timeout`` each, then kill."""
    for child in children:
        if child.poll() is None:
            child.terminate()
    for child in children:
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


@contextmanager
def supervise_children(timeout):
    """Yield a child list and guarantee coordinated cleanup on exit."""
    children = []
    try:
        yield children
    finally:
        terminate_children(children, timeout)
