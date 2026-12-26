"""Single bounded Docker CLI runner.

Docker access is still limited by ``/var/run/docker.sock`` permissions on the
host; this module only guarantees safe argv passing (no shell), a timeout and
an output size limit. Wave 2 services should adopt ``run``/``output`` instead
of keeping their own ``subprocess.run(['docker', ...])`` call sites.
"""
import math
import subprocess

from app import config as cfg
from app.domain.errors import Problem
from app.infrastructure.errors import map_docker_error

_UNSET = object()


def normalize_argv(args):
    """Validate a Docker argument iterable and prefix the ``docker`` binary."""
    if isinstance(args, (str, bytes)):
        raise ValueError('docker arguments must be an iterable of strings')
    try:
        args = list(args)
    except TypeError as e:
        raise ValueError('docker arguments must be an iterable of strings') from e
    if not args:
        raise ValueError('docker arguments must not be empty')
    for value in args:
        if not isinstance(value, str) or not value:
            raise ValueError('docker arguments must be non-empty strings')
        if '\x00' in value:
            raise ValueError('docker arguments must not contain NUL bytes')
    return ['docker', *args]


def run(args, *, input_bytes=_UNSET, timeout=None, check=True,
        merge_stderr=False):
    """Run ``docker`` with captured stdout/stderr and a hard timeout.

    ``input_bytes`` is omitted from ``subprocess.run`` unless explicitly
    supplied so callers that do not feed stdin keep the legacy call shape.
    ``merge_stderr`` folds stderr into stdout (used for ``docker logs``).
    """
    argv = normalize_argv(args)
    if timeout is None:
        timeout = cfg.DOCKER_TIMEOUT_SECONDS
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError('docker timeout must be a positive finite number')
    kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        'timeout': timeout,
        'check': check,
    }
    if input_bytes is not _UNSET:
        kwargs['input'] = input_bytes
    return subprocess.run(argv, **kwargs)


def output(args, *, input_bytes=_UNSET, timeout=None,
           limit=cfg.DOCKER_OUTPUT_LIMIT, merge_stderr=False, decode=True):
    """Run Docker and return bounded output, mapping failures to ``Problem``."""
    if type(limit) is not int or limit < 0:
        raise ValueError('docker output limit must be a non-negative integer')
    try:
        result = run(
            args,
            input_bytes=input_bytes,
            timeout=timeout,
            check=True,
            merge_stderr=merge_stderr,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            OSError) as error:
        raise map_docker_error(error) from error
    raw = result.stdout or b''
    if len(raw) > limit:
        raise Problem(503, cfg.ERR_OUTPUT_LIMIT.format(limit=limit))
    return raw.decode('utf-8', 'replace') if decode else raw


def command_output(*args, logs=False, limit=cfg.DOCKER_OUTPUT_LIMIT):
    """Compatibility wrapper matching ``miner.docker(*args, logs=...)``.

    Returns decoded text, maps failures to 503 ``Problem`` and merges stderr
    when ``logs=True``.
    """
    return output(
        args,
        timeout=cfg.DOCKER_TIMEOUT_SECONDS,
        limit=limit,
        merge_stderr=logs,
        decode=True,
    )
