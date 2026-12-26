"""Declarative registry for Telegram callbacks and deferred text flows.

The module is free of the ``telegram`` runtime so the adapter contract can be
inspected and tested without python-telegram-bot installed. ``main.py`` owns
the async handlers and network calls; this module owns which callback ops and
deferred flows exist, how they are scoped and which handler key serves them.
"""
from dataclasses import dataclass

from app import config as cfg
from app.interfaces.telegram import ui
from app.services import miner, telegram_actions as actions

CHANNEL_MODE_KEYS = ('retention', 'aggregate_shortage', 'online_only')
CHANNEL_MODE_VALUES = ('inherit', 'yes', 'no')


@dataclass(frozen=True)
class CallbackOp:
    """Description of one callback operation.

    ``handler`` is the key into the async handler table in ``main.py``.
    ``scoped`` operations require the callback tag to match the active profile.
    ``deferred_key`` is the ``user_data`` entry a prompt callback seeds for a
    following text message. ``flow`` describes the response style: ``noop``,
    ``view`` (edit/reply rendered view), ``prompt`` (edit prompt text) or
    ``action`` (service mutation plus rendered view). ``allowed_actions`` and
    ``allowed_values`` list literal arguments accepted by the handler.
    """

    op: str
    handler: str
    scoped: bool = False
    deferred_key: str | None = None
    flow: str = 'view'
    prompt: str = ''
    deferred_value: str = ''
    prompt_profile: bool = False
    allowed_actions: tuple[str, ...] = ()
    allowed_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeferredFlow:
    """Description of one ``user_data`` text-input flow."""

    key: str
    parser: str
    handler: str
    completion: str  # 'view' or 'reply'
    allowed_actions: tuple[str, ...] = ()


def parse_text(text):
    return text


def parse_lines(text):
    """Split multi-line logins, stripping whitespace and a leading @."""
    return [
        line.strip().lstrip('@')
        for line in text.splitlines()
        if line.strip()
    ]


def parse_interval(text):
    """Return a valid interval in seconds, or ``None`` for invalid input."""
    if not text.isascii() or not text.isdigit():
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    if not cfg.INTERVAL_MIN_SECONDS <= value <= cfg.INTERVAL_MAX_SECONDS:
        return None
    return value


PARSERS = {
    'raw': parse_text,
    'lines': parse_lines,
    'interval': parse_interval,
}

_DEFERRED_FLOWS = (
    DeferredFlow(
        'await_profile_create', 'raw', 'profile_create', 'view'
    ),
    DeferredFlow(
        'await_profile_rename', 'raw', 'profile_rename', 'view'
    ),
    DeferredFlow('await_miner_add', 'raw', 'miner_add', 'reply'),
    DeferredFlow('await_miner_rename', 'raw', 'miner_rename', 'reply'),
    DeferredFlow('await_listadd', 'lines', 'list_add', 'reply'),
    DeferredFlow('await_interval', 'interval', 'interval', 'view'),
)
DEFERRED_FLOWS = _DEFERRED_FLOWS
DEFERRED_BY_KEY = {flow.key: flow for flow in DEFERRED_FLOWS}
# /start cancels every pending text flow, including the interval prompt.
START_CLEAR_KEYS = (
    *(flow.key for flow in DEFERRED_FLOWS), 'channel_action_profile',
)
# Stale-profile detection only knows the shared DEFERRED_KEYS contract.
STALE_CLEAR_KEYS = (*ui.DEFERRED_KEYS, 'channel_action_profile')


def _callback_ops():
    ops = [
        CallbackOp('noop', 'noop', flow='noop'),
        CallbackOp('pa', 'profile_switch', scoped=True, flow='action'),
        CallbackOp(
            'pc', 'prompt', scoped=True, flow='prompt',
            deferred_key='await_profile_create', deferred_value='true',
            prompt=cfg.PROFILE_CREATE_PROMPT, prompt_profile=True,
        ),
        CallbackOp('pdc', 'profile_delete', scoped=True, flow='action'),
        CallbackOp(
            'pr', 'prompt', scoped=True, flow='prompt',
            deferred_key='await_profile_rename', deferred_value='int_arg1',
            prompt=cfg.PROFILE_RENAME_PROMPT, prompt_profile=True,
        ),
        CallbackOp(
            'mineradd', 'prompt', scoped=True, flow='prompt',
            deferred_key='await_miner_add', deferred_value='true',
            prompt=cfg.MINER_ADD_PROMPT, prompt_profile=True,
        ),
        CallbackOp('mrestart', 'miner_restart', flow='action'),
        CallbackOp(
            'mset', 'miner_setting', scoped=True, flow='action',
            allowed_actions=miner.OPTIONS,
        ),
        CallbackOp('mdel', 'miner_delete', scoped=True, flow='action'),
        CallbackOp(
            'mrename', 'prompt', scoped=True, flow='prompt',
            deferred_key='await_miner_rename', deferred_value='arg1',
            prompt=cfg.MINER_RENAME_PROMPT, prompt_profile=True,
        ),
        CallbackOp(
            'listadd', 'prompt', scoped=True, flow='prompt',
            deferred_key='await_listadd', deferred_value='arg1',
            prompt=cfg.LIST_ADD_PROMPT, prompt_profile=True,
        ),
        CallbackOp('move', 'list_move', scoped=True, flow='action'),
        CallbackOp('listdel', 'list_delete', scoped=True, flow='action'),
        CallbackOp(
            'interval', 'prompt', flow='prompt',
            deferred_key='await_interval', deferred_value='true',
            prompt=cfg.INTERVAL_PROMPT,
        ),
        CallbackOp('refresh', 'refresh', flow='action'),
        CallbackOp('refreshdiag', 'refresh', flow='action'),
        CallbackOp('allalerts', 'legacy_all', flow='action'),
        CallbackOp('allretention', 'legacy_all', flow='action'),
        CallbackOp('allaggregate', 'legacy_all', flow='action'),
        CallbackOp(
            'chmode', 'channel_mode', scoped=True, flow='action',
            allowed_actions=CHANNEL_MODE_KEYS,
            allowed_values=CHANNEL_MODE_VALUES,
        ),
        CallbackOp('retainchannel', 'channel_settings_hint', flow='action'),
        CallbackOp('aggregatechannel', 'channel_settings_hint', flow='action'),
        CallbackOp('deleteconfirm', 'archive_prepare', flow='action'),
        CallbackOp('delete', 'archive_confirm', flow='action'),
        CallbackOp('toggle', 'toggle_reward', scoped=True, flow='action'),
        CallbackOp('alerts', 'channel_alerts', scoped=True, flow='action'),
        CallbackOp('clear', 'channel_alerts', scoped=True, flow='action'),
    ]
    ops.extend(
        CallbackOp(op, 'toggle_global', flow='action')
        for op in actions.GLOBAL_ACTION_KEYS
    )
    ops.extend(
        CallbackOp(op, 'show_view', flow='view')
        for op in (
            'home', 'channels', 'watched', 'miner', 'minerch', 'lists',
            'listitem', 'channel', 'rewards', 'chsettings', 'clearconfirm',
            'settings', 'diagnostics', 'profiles', 'pdelete',
        )
    )
    return tuple(ops)


CALLBACK_OPS_LIST = _callback_ops()
CALLBACK_OPS = {spec.op: spec for spec in CALLBACK_OPS_LIST}
DEFAULT_CALLBACK_OP = CallbackOp('', 'show_view', flow='view')


def callback_op(op):
    """Return the registered callback description, or the view fallback."""
    return CALLBACK_OPS.get(op, DEFAULT_CALLBACK_OP)


def resolve_deferred_value(kind, parts):
    """Resolve the value stored in ``user_data`` for a prompt callback."""
    if kind == 'true':
        return True
    if kind == 'arg1':
        return parts[1]
    if kind == 'int_arg1':
        return int(parts[1])
    raise ValueError('unknown deferred value kind')
