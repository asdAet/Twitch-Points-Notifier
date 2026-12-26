"""Pure Twitch login, operation id and list value validation."""
import re

from app import config as cfg
from app.domain.errors import Problem

LOGIN = re.compile(
    r'[a-zA-Z0-9_]{1,%d}\Z' % cfg.LOGIN_MAX_LENGTH, re.ASCII
)
OPERATION_ID = re.compile(
    r'[a-zA-Z0-9_-]{1,%d}\Z' % cfg.OPERATION_ID_MAX_LENGTH, re.ASCII
)
LIST_VALUES = ('white', 'black')


def is_valid_login(value):
    return isinstance(value, str) and LOGIN.fullmatch(value) is not None


def login_value(value):
    if not is_valid_login(value):
        raise Problem(400, cfg.ERR_INVALID_LOGIN)
    return value.lower()


def is_valid_operation_id(value):
    return isinstance(value, str) and OPERATION_ID.fullmatch(value) is not None


def operation_id_value(value):
    if not is_valid_operation_id(value):
        raise Problem(400, cfg.ERR_INVALID_OPERATION_ID)
    return value


def list_value(value):
    if value not in ('white', 'black', None):
        raise Problem(400, cfg.ERR_EXPECTED_LIST_VALUE)
    return 'none' if value is None else value


def list_kind(value):
    """Return a stored list value (white/black/none) or raise Problem."""
    return list_value(value)
