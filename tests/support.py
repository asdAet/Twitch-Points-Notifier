"""Shared stdlib-only helpers for the unittest suite."""
from contextlib import contextmanager
import importlib.util
import os
import sys
import tempfile
from unittest import mock

from app.infrastructure.storage import Storage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN_TELEGRAM_PATH = os.path.join(
    ROOT, 'app/interfaces/telegram/main.py'
)
_MISSING = object()


def read_source(relative_path):
    with open(os.path.join(ROOT, relative_path), encoding='utf-8') as f:
        return f.read()


@contextmanager
def temp_dir(prefix='twh-test-'):
    with tempfile.TemporaryDirectory(prefix=prefix) as path:
        yield path


@contextmanager
def env_patch(**values):
    """Temporarily set/remove environment variables without logging values."""
    with mock.patch.dict(os.environ, {}, clear=False):
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)
        yield


def open_storage(directory, name='bot.sqlite3'):
    return Storage(os.path.join(directory, name))


def load_module_from_path(name, path, fake_modules=None):
    """Load a module by path with temporary sys.modules replacements.

    Both the synthetic module name and any injected ``fake_modules`` entries
    are restored after loading, so tests cannot leak imports into each other.
    """
    fake_modules = fake_modules or {}
    saved_fakes = {
        module_name: sys.modules.get(module_name, _MISSING)
        for module_name in fake_modules
    }
    saved_module = sys.modules.get(name, _MISSING)
    try:
        sys.modules.update(fake_modules)
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        if saved_module is _MISSING:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved_module
        for module_name, previous in saved_fakes.items():
            if previous is _MISSING:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = previous
