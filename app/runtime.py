"""Central environment access for all process roles.

This module is deliberately dependency-light so bootstrap modules can import it
without pulling in storage or service modules. Role allowlists are explicit:
children never inherit unrelated host/container variables.
"""
from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping

from app import config as cfg

# Base process variables needed by the interpreter, locale, proxies and TLS.
BASE_ENV_PREFIXES = (
    'PATH', 'HOME', 'LANG', 'LC_', 'TZ', 'PYTHON', 'SSL_',
    'REQUESTS_', 'CURL_', 'NO_PROXY', 'no_proxy',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy',
)

# Application variables that make up each process role.
#
# ``MINER_LOG_PATH`` belongs to the miner container environment: remote scripts
# read it there through ``docker exec`` and the bot container never needs it.
_COLLECTOR_ENV = (
    'BOT_DB', 'MINER_CONTAINER', 'LOG_RETENTION_DAYS',
)
_TELEGRAM_ENV = (
    'BOT_TOKEN', 'TELEGRAM_USER_ID', 'BOT_DB', 'MINER_CONFIG',
    'MINER_CONTAINER', 'LOG_RETENTION_DAYS', 'MINER_SYNC_INTERVAL',
)
_API_ENV = (
    'MINER_API_KEY', 'BOT_DB', 'MINER_CONFIG', 'MINER_CONTAINER',
    'LOG_RETENTION_DAYS', 'MINER_SYNC_INTERVAL',
)
# The launcher starts only the collector and Telegram bot, so it receives the
# Telegram credentials without the HTTP API key. The supervisor keeps both
# secrets because it spawns the launcher and the API as separate children.
_LAUNCHER_ENV = _TELEGRAM_ENV
_SUPERVISOR_ENV = tuple(dict.fromkeys(_TELEGRAM_ENV + _API_ENV))

ROLE_ENV: dict[str, tuple[str, ...]] = {
    'supervisor': _SUPERVISOR_ENV,
    'launcher': _LAUNCHER_ENV,
    'telegram': _TELEGRAM_ENV,
    'api': _API_ENV,
    'collector': _COLLECTOR_ENV,
}

# Convenient aliases used by bootstrap modules and tests.
SUPERVISOR_ENV = ROLE_ENV['supervisor']
LAUNCHER_ENV = ROLE_ENV['launcher']
TELEGRAM_ENV = ROLE_ENV['telegram']
BOT_ENV = TELEGRAM_ENV
API_ENV = ROLE_ENV['api']
COLLECTOR_ENV = ROLE_ENV['collector']


def _source(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def filtered_env(
    allowed: Iterable[str],
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return environment entries allowed by name or base prefix."""
    source = _source(environ)
    allowed_names = set(allowed)
    return {
        key: value
        for key, value in source.items()
        if key in allowed_names
        or any(key.startswith(prefix) for prefix in BASE_ENV_PREFIXES)
    }


def role_env(
    role: str,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the filtered environment for a named role."""
    try:
        allowed = ROLE_ENV[role]
    except KeyError as e:
        raise ValueError(f'unknown process role: {role}') from e
    return filtered_env(allowed, environ)


def env_str(
    name: str,
    default: str = '',
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    value = _source(environ).get(name)
    return value if isinstance(value, str) else default


def env_required(
    name: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return a required non-empty environment value or fail fast."""
    value = env_str(name, '', environ=environ)
    if not value:
        raise RuntimeError(f'missing required environment variable: {name}')
    return value


def env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Parse an integer environment value; return ``default`` when unusable."""
    raw = _source(environ).get(name)
    if not isinstance(raw, str):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if minimum is not None and value < minimum:
        return default
    if maximum is not None and value > maximum:
        return default
    return value


def env_float(
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Parse a finite float environment value; return ``default`` when unusable."""
    raw = _source(environ).get(name)
    if not isinstance(raw, str):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(value):
        return default
    if minimum is not None and value < minimum:
        return default
    if maximum is not None and value > maximum:
        return default
    return value


_TRUE = frozenset(('1', 'true', 'yes', 'on', 'y', 't'))
_FALSE = frozenset(('0', 'false', 'no', 'off', 'n', 'f'))


def env_bool(
    name: str,
    default: bool = False,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Parse a boolean environment value; return ``default`` when unusable."""
    raw = _source(environ).get(name)
    if not isinstance(raw, str):
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return default


# Compatibility helpers used by services when reading known settings.
def bot_db(environ: Mapping[str, str] | None = None) -> str:
    return env_str('BOT_DB', cfg.BOT_DB, environ=environ)


def miner_config(environ: Mapping[str, str] | None = None) -> str:
    return env_str('MINER_CONFIG', cfg.MINER_CONFIG, environ=environ)


def miner_container(environ: Mapping[str, str] | None = None) -> str:
    return env_str('MINER_CONTAINER', cfg.MINER_CONTAINER, environ=environ)


def log_retention_days(environ: Mapping[str, str] | None = None) -> int:
    return env_int(
        'LOG_RETENTION_DAYS', cfg.LOG_RETENTION_DAYS, minimum=0,
        environ=environ,
    )


def miner_sync_interval(
    default: int = 30,
    environ: Mapping[str, str] | None = None,
) -> int:
    return env_int('MINER_SYNC_INTERVAL', default, minimum=1, environ=environ)


__all__ = [
    'API_ENV', 'BASE_ENV_PREFIXES', 'BOT_ENV', 'COLLECTOR_ENV',
    'LAUNCHER_ENV', 'ROLE_ENV', 'SUPERVISOR_ENV', 'TELEGRAM_ENV',
    'bot_db', 'env_bool', 'env_float', 'env_int', 'env_required', 'env_str',
    'filtered_env', 'log_retention_days', 'miner_config', 'miner_container',
    'miner_sync_interval', 'role_env',
]
