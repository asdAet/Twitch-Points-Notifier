"""Pure channel/global mode rules shared by storage and adapters."""
from app import config as cfg
from app.domain.errors import Problem

MODE_INHERIT = 'inherit'
MODE_YES = 'yes'
MODE_NO = 'no'

CHANNEL_MODE_KEYS = ('retention', 'aggregate_shortage', 'online_only')
CHANNEL_MODE_VALUES = ('inherit', 'yes', 'no')
FLAG_VALUES = ('yes', 'no')

CHANNEL_MODE_DEFAULTS = {
    key: cfg.DEFAULT_CHANNEL_MODE for key in CHANNEL_MODE_KEYS
}
GLOBAL_MODE_KEYS = {
    'retention': 'retention_global',
    'aggregate_shortage': 'aggregate_shortage_global',
    'online_only': 'online_only_global',
}
GLOBAL_MODE_DEFAULTS = {
    'retention_global': cfg.DEFAULT_RETENTION_GLOBAL,
    'aggregate_shortage_global': cfg.DEFAULT_AGGREGATE_SHORTAGE_GLOBAL,
    'online_only_global': cfg.DEFAULT_ONLINE_ONLY_GLOBAL,
}
GLOBAL_FLAG_KEYS = (
    'hide_default_rewards',
    'reward_availability_global',
    'reward_price_global',
)
GLOBAL_FLAG_DEFAULTS = {
    'hide_default_rewards': cfg.DEFAULT_HIDE_DEFAULT_REWARDS,
    'reward_availability_global': cfg.DEFAULT_REWARD_AVAILABILITY_GLOBAL,
    'reward_price_global': cfg.DEFAULT_REWARD_PRICE_GLOBAL,
}
GLOBAL_SETTING_DEFAULTS = {**GLOBAL_MODE_DEFAULTS, **GLOBAL_FLAG_DEFAULTS}
GLOBAL_MODE_KEY_SET = frozenset(GLOBAL_MODE_KEYS.values())
GLOBAL_FLAG_KEY_SET = frozenset(GLOBAL_FLAG_KEYS)

CHANNEL_OPTIONS_KEYS = frozenset(('alerts', *CHANNEL_MODE_KEYS))
SETTINGS_KEYS = frozenset(('interval', *GLOBAL_SETTING_DEFAULTS))
INTERVAL_MIN = cfg.INTERVAL_MIN_SECONDS
INTERVAL_MAX = cfg.INTERVAL_MAX_SECONDS

REWARD_NOTIFY_KEYS = {
    'reward_availability_global': 'availability',
    'reward_price_global': 'price',
}


def channel_mode_key(key, channel_id):
    if key not in CHANNEL_MODE_KEYS:
        raise ValueError('Invalid channel setting')
    return f'{key}:{channel_id}'


def normalize_channel_mode(value):
    """Stored channel mode; corrupt values behave as ``inherit``."""
    return value if value in CHANNEL_MODE_VALUES else MODE_INHERIT


def normalize_global_flag(value, default=MODE_NO):
    return value if value in FLAG_VALUES else default


def resolve_mode(channel_mode, global_value):
    """Return ``(stored_mode, effective_bool)`` without trusting stored data."""
    mode = normalize_channel_mode(channel_mode)
    effective = global_value if mode == MODE_INHERIT else mode
    return mode, effective == MODE_YES


def resolve_flag(value, default):
    return normalize_global_flag(value, default) == MODE_YES


def is_valid_interval(value):
    return type(value) is int and INTERVAL_MIN <= value <= INTERVAL_MAX


def is_valid_channel_mode(value):
    return value in CHANNEL_MODE_VALUES


def is_valid_flag(value):
    return value in FLAG_VALUES


def validate_channel_options(payload):
    if not isinstance(payload, dict) or not payload or set(payload) - CHANNEL_OPTIONS_KEYS:
        raise Problem(400, cfg.ERR_EXPECTED_OPTIONS)
    if 'alerts' in payload and type(payload['alerts']) is not bool:
        raise Problem(400, cfg.ERR_ALERTS_BOOL)
    for key in CHANNEL_MODE_KEYS:
        if key in payload and payload[key] not in CHANNEL_MODE_VALUES:
            raise Problem(400, cfg.ERR_OPTION_MODE.format(key=key))
    return payload


def validate_settings(payload):
    if not isinstance(payload, dict) or not payload or set(payload) - SETTINGS_KEYS:
        raise Problem(400, cfg.ERR_INVALID_SETTINGS)
    if 'interval' in payload and not is_valid_interval(payload['interval']):
        raise Problem(
            400,
            cfg.ERR_INTERVAL_RANGE.format(min=INTERVAL_MIN, max=INTERVAL_MAX),
        )
    for key in SETTINGS_KEYS - {'interval'}:
        if key in payload and payload[key] not in FLAG_VALUES:
            raise Problem(400, cfg.ERR_FLAG_MODE.format(key=key))
    return payload
