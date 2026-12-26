"""Map infrastructure failures to domain-level ``Problem`` errors."""
import subprocess

from app import config as cfg
from app.domain.errors import Problem


def map_sqlite_error(error, *, write=False):
    """Translate a SQLite error into the public 503 ``Problem``.

    Writes surface ``ERR_DB_ERROR`` while reads keep ``ERR_DB_UNAVAILABLE``
    so existing API/bot behaviour stays unchanged.
    """
    del error
    message = cfg.ERR_DB_ERROR if write else cfg.ERR_DB_UNAVAILABLE
    return Problem(503, message)


def map_docker_error(error):
    """Translate Docker CLI failures into the public 503 ``Problem``."""
    if isinstance(error, Problem):
        return error
    if isinstance(error, subprocess.CalledProcessError):
        return Problem(503, cfg.ERR_DOCKER_FAILED)
    if isinstance(error, (subprocess.TimeoutExpired, OSError)):
        return Problem(503, cfg.ERR_DOCKER_UNAVAILABLE)
    return Problem(503, cfg.ERR_DOCKER_FAILED)


def sqlite_problem(error, *, write=False):
    """Return a mapped ``Problem`` chained from the original SQLite error."""
    problem = map_sqlite_error(error, write=write)
    problem.__cause__ = error
    return problem


def docker_problem(error):
    """Return a mapped ``Problem`` chained from the original Docker error."""
    problem = map_docker_error(error)
    problem.__cause__ = error
    return problem
