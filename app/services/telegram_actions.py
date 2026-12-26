"""Telegram use cases independent of the Telegram runtime.

All data access lives here: reads use ``storage.read()`` and mutations take the
profile lock, recover any pending profile switch and then use either one
``storage.tx()`` or the miner/profile services that own their transaction.
The async adapter in ``app.interfaces.telegram.main`` only translates button
descriptors and performs network calls outside these locks.
"""
from contextlib import contextmanager
import re
import time
from typing import NamedTuple

from app import config as cfg
from app.domain import modes as domain_modes
from app.infrastructure.storage import Storage
from app.services import archives as archive_service
from app.services import miner, profiles, settings as settings_service

PAGE = cfg.TELEGRAM_PAGE_SIZE
DEFAULT_REWARD_SUFFIX = re.compile(r'^[A-Z][A-Z0-9_]*$')
NOTIFY_CLAIM_TIMEOUT = 120

GLOBAL_ACTION_KEYS = {
    'retainglobal': 'retention_global',
    'aggregateglobal': 'aggregate_shortage_global',
    'onlineonlyglobal': 'online_only_global',
    'hidedefault': 'hide_default_rewards',
    'availglobal': 'reward_availability_global',
    'priceglobal': 'reward_price_global',
}


class Button(NamedTuple):
    text: str
    callback_data: str
    style: str | None = None


@contextmanager
def _profile_mutation():
    """Serialize a mutation with profile switches and recover interrupted ones."""
    with profiles.lock():
        profiles.recover()
        yield


def short(value, limit=45):
    return (value[:limit - 1] + '…') if len(value) > limit else value


def page_buttons(prefix, page, count):
    pages = max(1, (count + PAGE - 1) // PAGE)
    buttons = []
    if pages > 1:
        buttons.append(Button(cfg.BTN_PREV, f'{prefix}:{(page - 1) % pages}'))
    buttons.append(Button(f'{page + 1}/{pages}', 'noop'))
    if pages > 1:
        buttons.append(Button(cfg.BTN_NEXT, f'{prefix}:{(page + 1) % pages}'))
    return buttons


def channel(c, row_id):
    return settings_service.channel_row(c, row_id)


def source_status(c):
    status = Storage.get(c, 'source_status', cfg.DEFAULT_SOURCE_STATUS)
    if not Storage.get(c, 'heartbeat', ''):
        return status
    try:
        hb, interval = Storage.heartbeat(c)
    except (ValueError, TypeError, OverflowError):
        return cfg.COLLECTOR_STATUS_ERROR
    return (
        status if Storage.heartbeat_fresh(hb, interval) else cfg.COLLECTOR_STALE
    )


def shortage(c, item):
    return Storage.shortage(c, item['id'], item['balance'], item['alerts'])


def is_default_reward(channel_id, reward_id):
    reward_id = str(reward_id or '')
    prefix = str(channel_id) + ':'
    return reward_id.startswith(prefix) and bool(
        DEFAULT_REWARD_SUFFIX.fullmatch(reward_id[len(prefix):])
    )


def _render_profiles(view, parts):
    with _profile_mutation():
        try:
            state = profiles.list_profiles()
            if view == 'pdelete':
                pid = int(parts[1])
                item = next(
                    (x for x in state['profiles'] if x['id'] == pid), None
                )
                if not item:
                    return (
                        cfg.PROFILE_NOT_FOUND,
                        [[Button(cfg.BTN_BACK_PROFILES, 'profiles:0')]],
                    )
                return (
                    cfg.PROFILE_DELETE_CONFIRM.format(name=item['name']),
                    [[
                        Button(cfg.BTN_DELETE, f'pdc:{pid}', 'danger'),
                        Button(cfg.BTN_CANCEL, 'profiles:0'),
                    ]],
                )
            page = int(parts[1]) if len(parts) > 1 else 0
            page = max(0, min(
                page, max(0, (len(state['profiles']) - 1) // PAGE)
            ))
            rows = []
            for item in state['profiles'][page * PAGE:(page + 1) * PAGE]:
                pid = item['id']
                active = pid == state['active']
                rows.append([
                    Button(
                        (cfg.CHECK_MARK if active else '') + short(item['name'], 35),
                        f'pa:{pid}' if not active else 'noop',
                    ),
                    Button(cfg.BTN_EDIT, f'pr:{pid}'),
                    Button(
                        cfg.BTN_DELETE_ICON,
                        f'pdelete:{pid}' if not active else 'noop',
                    ),
                ])
            rows += [
                [Button(cfg.BTN_PROFILE_CREATE, 'pc')],
                [Button(cfg.BTN_BACK_MENU, 'home:0')],
                page_buttons('profiles', page, len(state['profiles'])),
            ]
            return cfg.PROFILES_TITLE, rows
        except (miner.Problem, ValueError, IndexError) as error:
            return (
                cfg.PROFILES_UNAVAILABLE_PREFIX
                + getattr(error, 'msg', str(error)),
                [[Button(cfg.BTN_BACK_MENU, 'home:0')]],
            )


def render(storage, view):
    """Return ``(text, rows_of_Button)`` using a read-only connection."""
    parts = view.split(':')
    kind = parts[0]
    if kind in ('profiles', 'pdelete'):
        return _render_profiles(kind, parts)

    miner_channels = []
    miner_error = None
    if kind in ('home', 'channels', 'watched'):
        try:
            miner_channels = miner.config()
        except miner.Problem as error:
            miner_error = error.msg

    with storage.read() as c:
        rows = []
        if kind == 'home':
            page = int(parts[1]) if len(parts) > 1 else 0
            stored = settings_service.channels_with_watch(c)
            channels = []
            for item in miner_channels:
                row = stored.get(item['login'].lower())
                channels.append(
                    dict(row) if row is not None else {
                        'id': None, 'login': item['login'], 'balance': None,
                        'alerts': 0, 'has_watch': 0,
                    }
                )

            def home_sort_key(item):
                missing = shortage(c, item)
                if missing == 0:
                    return (0, 0, item['login'].lower())
                if missing is not None:
                    return (1, missing, item['login'].lower())
                return (2, 0, item['login'].lower())

            channels.sort(key=home_sort_key)
            page = max(0, min(
                page, max(0, (len(channels) - 1) // PAGE)
            ))
            notify_count = sum(
                1 for x in channels if x['alerts'] and x['has_watch']
            )
            text = cfg.HOME_TITLE.format(
                channel_count=len(channels),
                notify_count=notify_count,
                last_data=Storage.get(c, 'last_data', cfg.NO_VALUE),
            )
            for x in channels[page * PAGE:(page + 1) * PAGE]:
                balance = (
                    f"{x['balance']:,}" if x['balance'] is not None
                    else cfg.NO_DATA
                )
                missing = shortage(c, x)
                icon = (
                    cfg.ICON_HOME_READY if missing == 0
                    else cfg.ICON_HOME_SHORTAGE if missing is not None
                    else cfg.ICON_HOME_EMPTY
                )
                suffix = (
                    '' if missing is None
                    else cfg.HOME_SHORTAGE_SUFFIX.format(missing=missing)
                    if missing else cfg.HOME_READY_SUFFIX
                )
                text += cfg.HOME_CHANNEL_LINE.format(
                    icon=icon, login=x['login'], balance=balance, suffix=suffix
                )
            if miner_error:
                text += cfg.HOME_MINER_ERROR.format(error=miner_error)
            status = source_status(c)
            if status != 'ok':
                text += cfg.HOME_STATUS_WARNING.format(status=status)
            rows = [
                [
                    Button(cfg.BTN_CHANNELS, 'channels:last', 'primary'),
                    Button(cfg.BTN_NOTIFICATIONS, 'watched:0', 'primary'),
                ],
                [
                    Button(cfg.BTN_MINER, 'miner:0'),
                    Button(cfg.BTN_WHITELIST, 'lists:white:0'),
                    Button(cfg.BTN_BLACKLIST, 'lists:black:0'),
                ],
                [Button(cfg.BTN_PROFILES, 'profiles:0')],
                [Button(cfg.BTN_REFRESH_NOW, 'refresh')],
                [Button(cfg.BTN_SETTINGS, 'settings')],
                page_buttons('home', page, len(channels)),
            ]
        elif kind == 'miner':
            page = max(0, int(parts[1]) if len(parts) > 1 else 0)
            try:
                channels = miner.config()
            except miner.Problem as error:
                return (
                    cfg.MINER_UNAVAILABLE_PREFIX + error.msg,
                    [[Button(cfg.BTN_BACK_MENU, 'home:0')]],
                )
            page = max(0, min(
                page, max(0, (len(channels) - 1) // PAGE)
            ))
            text = cfg.MINER_SCREEN_TITLE.format(count=len(channels))
            rows = [
                [Button(x['login'], f"minerch:{x['login']}")]
                for x in channels[page * PAGE:(page + 1) * PAGE]
            ]
            rows += [
                [Button(cfg.BTN_ADD_CHANNEL, 'mineradd')],
                [Button(cfg.BTN_BACK_MENU, 'home:0')],
                page_buttons('miner', page, len(channels)),
            ]
        elif kind == 'minerch':
            login = parts[1]
            try:
                item = next(x for x in miner.config() if x['login'] == login)
            except (StopIteration, miner.Problem):
                return (
                    cfg.MINER_CHANNEL_NOT_FOUND,
                    [[Button(cfg.BTN_BACK_MINER, 'miner:0')]],
                )
            text = cfg.MINER_CHANNEL_TITLE.format(login=login)
            rows = []
            for key, label in dict(cfg.MINER_CHANNEL_SETTINGS).items():
                value = item['settings'].get(key)
                rows.append([Button(
                    label,
                    f'mset:{login}:{key}',
                    'success' if value is True else 'danger' if value is False else None,
                )])
            rows += [
                [Button(cfg.BTN_EDIT_NICK, f'mrename:{login}')],
                [Button(cfg.BTN_DELETE_FROM_MINER, f'mdel:{login}', 'danger')],
                [Button(cfg.BTN_RESTART_MINER, 'mrestart')],
                [Button(cfg.BTN_BACK_MINER, 'miner:0')],
            ]
        elif kind == 'lists':
            list_kind = parts[1] if len(parts) > 1 else 'white'
            if list_kind not in ('white', 'black'):
                return (
                    cfg.INVALID_LIST,
                    [[Button(cfg.BTN_BACK_MENU, 'home:0')]],
                )
            page = max(0, int(parts[2]) if len(parts) > 2 else 0)
            try:
                names = miner.lists_get()[list_kind]
            except miner.Problem as error:
                return (
                    cfg.LISTS_UNAVAILABLE_PREFIX + error.msg,
                    [[Button(cfg.BTN_BACK_MENU, 'home:0')]],
                )
            page = max(0, min(page, max(0, (len(names) - 1) // PAGE)))
            text = cfg.CHANNELS_TITLE_LINE.format(
                title=cfg.LIST_TITLES[list_kind], count=len(names)
            )
            rows = [
                [Button(name, f'listitem:{list_kind}:{name}')]
                for name in names[page * PAGE:(page + 1) * PAGE]
            ]
            rows += [
                [Button(cfg.BTN_ADD, f'listadd:{list_kind}')],
                [Button(cfg.BTN_BACK_MENU, 'home:0')],
                page_buttons(f'lists:{list_kind}', page, len(names)),
            ]
        elif kind == 'listitem':
            list_kind, login = parts[1], parts[2]
            title = cfg.LIST_TITLES[list_kind]
            text = cfg.LIST_ITEM_TITLE.format(title=title, login=login)
            target = 'black' if list_kind == 'white' else 'white'
            rows = [
                [Button(
                    cfg.MOVE_TO_LIST_BUTTON.format(target=target),
                    f'move:{login}:{target}',
                )],
                [Button(cfg.BTN_DELETE_FROM_LIST, f'listdel:{login}', 'danger')],
                [Button(cfg.BTN_BACK_LIST, f'lists:{list_kind}:0')],
            ]
        elif kind in ('channels', 'watched'):
            if kind == 'channels' and len(parts) > 1 and parts[1] == 'last':
                saved = Storage.get(c, 'channels_page', '0')
                page = int(saved) if saved.isascii() and saved.isdigit() else 0
            else:
                page = int(parts[1])
            miner_logins = {x['login'].lower() for x in miner_channels}
            channels = [
                row for row in settings_service.channel_rows(
                    c, watched=kind == 'watched'
                )
                if row['login'].lower() in miner_logins
            ]
            page = max(0, min(
                page, max(0, (len(channels) - 1) // PAGE)
            ))
            # channels:last is a pure read: never persist channels_page here.
            text = cfg.CHANNELS_TITLE_LINE.format(
                title=(
                    cfg.CHANNELS_TITLE if kind == 'channels'
                    else cfg.WATCHED_CHANNELS_TITLE
                ),
                count=len(channels),
            )
            if miner_error:
                text += cfg.HOME_MINER_ERROR.format(error=miner_error)
            for x in channels[page * PAGE:(page + 1) * PAGE]:
                active = bool(x['has_watch'] and x['alerts'])
                rows.append([Button(
                    short(x['login']),
                    f"channel:{x['rowid']}",
                    'success' if active else None,
                )])
            rows += [
                [Button(cfg.BTN_BACK_MENU, 'home:0')],
                page_buttons(kind, page, len(channels)),
            ]
        elif kind in ('channel', 'rewards', 'chsettings', 'clearconfirm'):
            ch = channel(c, int(parts[1]))
            if not ch:
                return (
                    cfg.CHANNEL_NOT_FOUND,
                    [[Button(cfg.BTN_BACK_MENU, 'home:0')]],
                )
            rid, cid = ch['rowid'], ch['id']
            if kind == 'channel':
                count = settings_service.channel_watch_count(c, cid)
                balance = (
                    f"{ch['balance']:,}" if ch['balance'] is not None
                    else cfg.NO_DATA
                )
                text = cfg.CHANNEL_SCREEN.format(
                    login=ch['login'], balance=balance,
                    updated=ch['balance_at'] or cfg.NO_DATA,
                    rewards_at=ch['rewards_at'] or cfg.NO_DATA,
                    reward_count=count,
                    alerts=cfg.ICON_ENABLED if ch['alerts'] else cfg.ICON_DISABLED,
                )
                rows = [
                    [Button(cfg.BTN_REWARDS_AND_NOTIFICATIONS, f'rewards:{rid}:0')],
                    [Button(cfg.BTN_CHANNEL_SETTINGS, f'chsettings:{rid}')],
                    [Button(cfg.BTN_BACK_CHANNELS, 'channels:last')],
                ]
            elif kind == 'rewards':
                page = int(parts[2])
                rewards = settings_service.channel_rewards(c, cid)
                if settings_service.global_enabled(c, 'hide_default_rewards'):
                    rewards = [
                        r for r in rewards
                        if not is_default_reward(cid, r['id'])
                    ]
                page = max(0, min(
                    page, max(0, (len(rewards) - 1) // PAGE)
                ))
                text = cfg.REWARDS_TITLE.format(login=ch['login'])
                if not rewards:
                    text += cfg.REWARDS_EMPTY
                for x in rewards[page * PAGE:(page + 1) * PAGE]:
                    # The button colour communicates selected/active state.
                    label = cfg.REWARD_LABEL.format(
                        title=short(x['title'], 32),
                        cost=x['cost'],
                        suffix='' if x['present'] else cfg.REWARD_MISSING_LABEL,
                    )
                    active = bool(x['selected'] and ch['alerts'])
                    rows.append([Button(
                        label,
                        f"toggle:{x['rowid']}:{page}",
                        'success' if active
                        else 'primary' if x['selected'] else None,
                    )])
                rows += [
                    [Button(cfg.BTN_BACK_CHANNEL, f'channel:{rid}')],
                    page_buttons(f'rewards:{rid}', page, len(rewards)),
                ]
            elif kind == 'chsettings':
                settings = [
                    (
                        key, label,
                        Storage.retention(c, cid) if key == 'retention'
                        else Storage.aggregate(c, cid)
                        if key == 'aggregate_shortage'
                        else Storage.online_only(c, cid),
                    )
                    for key, label in cfg.CHANNEL_SETTINGS_OPTIONS
                ]
                text = cfg.CHANNEL_SETTINGS_TITLE.format(
                    login=ch['login'],
                    alerts=(
                        cfg.CHANNEL_SETTINGS_ON if ch['alerts']
                        else cfg.CHANNEL_SETTINGS_OFF
                    ),
                )
                rows = [[Button(
                    cfg.BTN_ALERTS_PREFIX
                    + (cfg.BTN_ENABLED_SHORT if ch['alerts'] else cfg.BTN_DISABLED_SHORT),
                    f'alerts:{rid}',
                    'success' if ch['alerts'] else 'danger',
                )]]
                for key, label, (mode, effective) in settings:
                    text += cfg.CHANNEL_SETTINGS_LINE.format(
                        label=label,
                        state=(
                            cfg.CHANNEL_SETTINGS_EFFECTIVE_ON if effective
                            else cfg.CHANNEL_SETTINGS_EFFECTIVE_OFF
                        ),
                        mode=(
                            cfg.CHANNEL_SETTINGS_INHERIT
                            if mode == 'inherit'
                            else cfg.CHANNEL_SETTINGS_OWN
                        ),
                    )
                    rows.append([Button(label, 'noop')])
                    rows.append([
                        Button(
                            (cfg.CHECK_MARK if mode == value else '') + caption,
                            f'chmode:{rid}:{key}:{value}',
                            'success' if mode == value else None,
                        )
                        for value, caption in cfg.CHANNEL_SETTINGS_MODES
                    ])
                rows += [
                    [Button(cfg.BTN_CLEAR_ALL_REWARDS, f'clearconfirm:{rid}')],
                    [Button(cfg.BTN_BACK_CHANNEL, f'channel:{rid}')],
                ]
            else:
                text = cfg.CLEAR_CONFIRM
                rows = [[
                    Button(cfg.BTN_YES_CLEAR, f'clear:{rid}', 'danger'),
                    Button(cfg.BTN_CANCEL, f'chsettings:{rid}'),
                ]]
        elif kind == 'settings':
            flags = settings_service.global_flags(c)
            retention_global = flags['retention_global']
            aggregate_global = flags['aggregate_shortage_global']
            online_only = flags['online_only_global']
            hide_default_rewards = flags['hide_default_rewards']
            availability_global = flags['reward_availability_global']
            price_global = flags['reward_price_global']
            text = cfg.SETTINGS_SCREEN.format(
                interval=Storage.get(
                    c, 'interval', str(cfg.DEFAULT_INTERVAL_SECONDS)
                ),
                retention=cfg.SETTINGS_ON if retention_global else cfg.SETTINGS_OFF,
                aggregate=cfg.SETTINGS_ON if aggregate_global else cfg.SETTINGS_OFF,
                online_only=cfg.SETTINGS_ON if online_only else cfg.SETTINGS_OFF,
                hide_default=(
                    cfg.SETTINGS_HIDDEN if hide_default_rewards
                    else cfg.SETTINGS_SHOWN
                ),
                availability=(
                    cfg.SETTINGS_ON if availability_global else cfg.SETTINGS_OFF
                ),
                price=cfg.SETTINGS_ON if price_global else cfg.SETTINGS_OFF,
            )
            rows = [
                [Button(cfg.BTN_INTERVAL, 'interval')],
                [Button(
                    cfg.BTN_SAVE_NOTIFICATIONS, 'retainglobal',
                    'success' if retention_global else 'danger',
                )],
                [Button(
                    cfg.BTN_AGGREGATE_SHORTAGE, 'aggregateglobal',
                    'success' if aggregate_global else 'danger',
                )],
                [Button(
                    cfg.BTN_ONLY_ONLINE, 'onlineonlyglobal',
                    'success' if online_only else 'danger',
                )],
                [Button(
                    cfg.BTN_HIDE_DEFAULT, 'hidedefault',
                    'success' if hide_default_rewards else 'danger',
                )],
                [Button(
                    cfg.BTN_AVAILABILITY, 'availglobal',
                    'success' if availability_global else 'danger',
                )],
                [Button(
                    cfg.BTN_PRICE, 'priceglobal',
                    'success' if price_global else 'danger',
                )],
                [Button(cfg.BTN_DIAGNOSTICS, 'diagnostics')],
            ]
            if Storage.get(c, 'archive_present') == '1':
                rows.append([Button(cfg.BTN_DELETE_ARCHIVES, 'deleteconfirm')])
            rows.append([Button(cfg.BTN_BACK_MENU, 'home:0')])
        elif kind == 'deleteconfirm':
            confirmation = archive_service.read_confirmation(c, Storage)
            token = confirmation.get('token') if confirmation else None
            entries = confirmation.get('entries') if confirmation else None
            if not entries or not token:
                text = cfg.ARCHIVES_NOT_FOUND
                rows = [[Button(cfg.BTN_BACK_SETTINGS, 'settings')]]
            else:
                total = sum(e['size'] for e in entries)
                limit = 20
                names = '\n'.join(e['name'] for e in entries[:limit])
                if len(entries) > limit:
                    names += cfg.ARCHIVES_MORE.format(count=len(entries) - limit)
                text = cfg.ARCHIVES_CONFIRM.format(
                    count=len(entries), size_mib=total / 1048576, names=names
                )
                rows = [[
                    Button(cfg.BTN_YES_DELETE, 'delete:' + token, 'danger'),
                    Button(cfg.BTN_CANCEL, 'settings'),
                ]]
        elif kind == 'diagnostics':
            text = cfg.DIAGNOSTICS_SCREEN.format(
                source=source_status(c),
                last_check=Storage.get(c, 'last_check', cfg.NO_VALUE),
                last_data=Storage.get(c, 'last_data', cfg.NO_VALUE),
                parse_errors=Storage.get(c, 'parse_errors', '0'),
                outbox_count=settings_service.outbox_count(c),
                archive=(
                    cfg.DIAGNOSTICS_ARCHIVE_FOUND
                    if Storage.get(c, 'archive_present') == '1'
                    else cfg.DIAGNOSTICS_ARCHIVE_NOT_FOUND
                ),
            )
            rows = [[
                Button(cfg.BTN_CHECK, 'refreshdiag'),
                Button(cfg.BTN_BACK_SETTINGS, 'settings'),
            ]]
        else:
            return render(storage, 'home:0')
    return text, rows


# --- Profile mutations -----------------------------------------------------

def profile_switch(storage, pid):
    with _profile_mutation():
        return profiles.switch(pid)


def profile_create(storage, name):
    with _profile_mutation():
        return profiles.create(name)


def profile_rename(storage, pid, name):
    with _profile_mutation():
        return profiles.rename(pid, name)


def profile_delete(storage, pid):
    with _profile_mutation():
        return profiles.delete(pid)


# --- Miner and list mutations ---------------------------------------------

def add_miner_channel(storage, value):
    login = miner.login_value(value)
    with _profile_mutation():
        miner.config('add', payload={
            'login': login, 'make_predictions': False, 'follow_raid': True,
            'claim_drops': True, 'watch_streak': True,
        })
    return login


def rename_miner_channel(storage, old_login, value):
    login = miner.login_value(value)
    with _profile_mutation():
        miner.config('edit', old_login, {'login': login})
    return login


def delete_miner_channel(storage, login):
    with _profile_mutation():
        miner.config('delete', login)


def toggle_miner_setting(storage, login, field):
    with _profile_mutation():
        item = next(x for x in miner.config() if x['login'] == login)
        current = item['settings'].get(field)
        value = not current if isinstance(current, bool) else True
        miner.config('edit', login, {field: value})


def restart_miner(storage):
    # Docker can be slow; never hold the profile lock or block a pending recovery.
    miner.docker('restart', '--time', '20', miner.MINER)


def move_list_entry(storage, login, target):
    with _profile_mutation():
        miner.lists_put(login, {'list': target})


def delete_list_entry(storage, login):
    with _profile_mutation():
        miner.lists_put(login, {'list': None})


def add_list_entries(storage, kind, names):
    if kind not in ('white', 'black'):
        raise ValueError('invalid list kind')
    done = []
    errors = []
    with _profile_mutation():
        for index, name in enumerate(names):
            try:
                miner.lists_put(name, {
                    'list': kind,
                    'operation_id': f'tg-{time.time_ns()}-{index}',
                })
                done.append(miner.login_value(name))
            except miner.Problem as error:
                errors.append(f'{name}: {error.msg}')
    message = cfg.LIST_ADDED.format(kind=kind, count=len(done))
    if errors:
        shown = errors[:cfg.MAX_LIST_ERRORS]
        message += cfg.LIST_ERRORS_HEADER + '\n'.join(shown)
        if len(errors) > len(shown):
            message += cfg.LIST_ERRORS_MORE.format(count=len(errors) - len(shown))
    return message


# --- Channel/settings mutations -------------------------------------------

def toggle_global_setting(storage, action):
    key = GLOBAL_ACTION_KEYS.get(action, action)
    if key not in domain_modes.GLOBAL_SETTING_DEFAULTS:
        raise ValueError('invalid global setting')
    with _profile_mutation():
        with storage.tx() as c:
            settings_service.toggle_global_flag(c, storage, key)


def set_channel_mode_by_row(storage, row, key, mode):
    if key not in ('retention', 'aggregate_shortage', 'online_only'):
        raise ValueError('invalid channel setting')
    if mode not in ('inherit', 'yes', 'no'):
        raise ValueError('invalid channel mode')
    with _profile_mutation():
        with storage.tx() as c:
            ch = channel(c, row)
            if not ch:
                return False
            Storage.set_channel_mode(c, ch['id'], key, mode)
            return True


def toggle_channel_alerts_by_row(storage, row):
    with _profile_mutation():
        with storage.tx() as c:
            ch = channel(c, row)
            if not ch:
                return False
            Storage.toggle_channel_alerts(c, ch['id'])
            return True


def clear_channel_watches_by_row(storage, row):
    with _profile_mutation():
        with storage.tx() as c:
            ch = channel(c, row)
            if not ch:
                return False
            Storage.clear_channel_watches(c, ch['id'])
            return True


def toggle_reward_by_row(storage, reward_row, page):
    view = 'home:0'
    notice = ''
    with _profile_mutation():
        with storage.tx() as c:
            reward = settings_service.reward_row(c, reward_row)
            if not reward:
                notice = cfg.REWARD_NOT_FOUND
            else:
                view = f"rewards:{reward['chrow']}:{page}"
                selected = settings_service.watch_selected(
                    c, reward['channel_id'], reward['id']
                )
                if selected:
                    Storage.detach_watch(
                        c, reward['channel_id'], reward['id']
                    )
                elif not reward['present']:
                    notice = cfg.REWARD_MISSING
                else:
                    Storage.attach_watch(
                        c, reward['channel_id'], reward['id']
                    )
    return view, notice


def set_interval(storage, seconds):
    if not domain_modes.is_valid_interval(seconds):
        raise ValueError('invalid interval')
    with _profile_mutation():
        with storage.tx() as c:
            Storage.put(c, 'interval', seconds)
            Storage.put(c, 'refresh_request', time.time_ns())


def request_refresh(storage):
    with _profile_mutation():
        with storage.tx() as c:
            seq = miner.safe_int(Storage.get(c, 'scan_seq', '0'), 0)
            before = miner.safe_int(Storage.get(c, 'total_events', '0'), 0)
            Storage.put(c, 'refresh_request', time.time_ns())
            return seq, before


def refresh_status(storage, seq, before):
    """Read refresh progress without taking the profile lock."""
    with storage.read() as c:
        if miner.safe_int(Storage.get(c, 'scan_seq', '0'), 0) <= seq:
            return None
        status = Storage.get(c, 'source_status')
        if status != 'ok':
            return cfg.REFRESH_READ_ERROR
        if Storage.get(c, 'caught_up') == '1':
            count = (
                miner.safe_int(Storage.get(c, 'total_events', '0'), 0) - before
            )
            return (
                cfg.REFRESH_DONE_NEW.format(count=count)
                if count else cfg.REFRESH_DONE_NONE
            )
        return None


# --- Archive confirmation mutations ---------------------------------------

def prepare_archive_confirmation(storage):
    with _profile_mutation():
        with storage.tx() as c:
            archive_service.prepare_confirmation(c, Storage)


def confirm_archive_delete(storage, token):
    notice = ''
    with _profile_mutation():
        with storage.tx() as c:
            status, _entries = archive_service.confirm_and_queue(
                c, Storage, token, cfg.DELETE_REQUEST_SENT
            )
            if status == 'invalid':
                if archive_service.read_confirmation(c, Storage) is not None:
                    archive_service.clear_confirmation(c, Storage)
                notice = cfg.CONFIRMATION_EXPIRED
            elif status == 'pending':
                notice = cfg.DELETE_ALREADY_PENDING
    return notice


# --- Notification queue ----------------------------------------------------

def claim_notification(storage, now, timeout):
    with storage.tx() as c:
        return Storage.claim_next(c, now, timeout)


def release_notification(storage, item):
    with storage.tx() as c:
        return Storage.release_claim(c, item)


def confirm_notification(storage, item):
    with storage.tx() as c:
        return Storage.confirm_delivery(c, item)
