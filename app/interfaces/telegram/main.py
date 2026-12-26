"""Telegram-интерфейс. Доступ ограничен одним Telegram user ID."""
import asyncio
import io
import logging
import os
import sqlite3
import time
import traceback

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters,
)

from app import config as cfg
from app import runtime
from app.infrastructure.storage import Storage
from app.interfaces.telegram import operations, ui
from app.services import miner, profiles, telegram_actions as actions

NOTIFY_DB_RETRIES = 5
REFRESH_POLL_ATTEMPTS = 30
REFRESH_POLL_SECONDS = .5


def allowed(update, owner):
    return (
        owner is not None
        and update.effective_user
        and update.effective_user.id == owner
        and update.effective_chat
        and update.effective_chat.type == 'private'
    )


def _markup(rows, active):
    token = ui.base36(active) if active is not None else None
    keyboard = []
    for row in rows:
        out = []
        for button in row:
            data = button.callback_data
            if token is not None:
                data = ui.tag_callback_data(data, token)
            if button.style is None:
                out.append(B(button.text, callback_data=data))
            else:
                out.append(
                    B(button.text, callback_data=data, style=button.style)
                )
        keyboard.append(out)
    return M(keyboard)


async def _render_view(storage, view):
    text, rows = await asyncio.to_thread(actions.render, storage, view)
    active = await asyncio.to_thread(profiles.active_id)
    return text, _markup(rows, active)


async def show(update, storage, view, notice=''):
    try:
        text, markup = await _render_view(storage, view)
    except ui.CallbackTooLong:
        # A scoped action does not fit into callback_data. Never truncate it:
        # fall back to the main menu with an explicit notice instead.
        notice = (notice + '\n\n' if notice else '') + cfg.CALLBACK_TOO_LONG
        try:
            text, markup = await _render_view(storage, 'home:0')
        except ui.CallbackTooLong:
            text = cfg.CALLBACK_TOO_LONG
            markup = None
            notice = ''
    if notice:
        text += '\n\n' + notice
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text, reply_markup=markup
            )
        except BadRequest as error:
            if 'not modified' not in str(error).lower():
                raise
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)


async def start(update, ctx):
    owner = ctx.bot_data.get('owner')
    if not allowed(update, owner):
        return
    for key in operations.START_CLEAR_KEYS:
        ctx.user_data.pop(key, None)
    await show(update, ctx.bot_data['storage'], 'home:0')


# --- Callback handlers -----------------------------------------------------

async def _op_noop(update, ctx, q, storage, current, view, parts, spec):
    return


async def _op_show_view(update, ctx, q, storage, current, view, parts, spec):
    await show(update, storage, view if spec.op else 'home:0')


async def _op_prompt(update, ctx, q, storage, current, view, parts, spec):
    value = operations.resolve_deferred_value(spec.deferred_value, parts)
    if spec.prompt_profile:
        ctx.user_data['channel_action_profile'] = current
    ctx.user_data[spec.deferred_key] = value
    await q.edit_message_text(spec.prompt)


async def _op_profile_switch(
    update, ctx, q, storage, current, view, parts, spec
):
    try:
        result = await asyncio.to_thread(
            actions.profile_switch, storage, int(parts[1])
        )
        notice = (
            cfg.PROFILE_SWITCHED_RESTART
            if result['restart_required']
            else cfg.PROFILE_ALREADY_ACTIVE
        )
        await show(update, storage, 'profiles:0', notice)
    except miner.Problem as error:
        await show(
            update, storage, 'profiles:0',
            cfg.PROFILE_SWITCH_FAILED_PREFIX + error.msg,
        )


async def _op_profile_delete(
    update, ctx, q, storage, current, view, parts, spec
):
    try:
        await asyncio.to_thread(
            actions.profile_delete, storage, int(parts[1])
        )
        await show(update, storage, 'profiles:0', cfg.PROFILE_DELETED)
    except miner.Problem as error:
        await show(
            update, storage, 'profiles:0',
            cfg.PROFILE_DELETE_FAILED_PREFIX + error.msg,
        )


async def _op_miner_restart(
    update, ctx, q, storage, current, view, parts, spec
):
    try:
        await asyncio.to_thread(actions.restart_miner, storage)
        await show(update, storage, 'miner:0', cfg.MINER_RESTARTED)
    except miner.Problem as error:
        await show(
            update, storage, 'miner:0',
            cfg.MINER_RESTART_FAILED_PREFIX + error.msg,
        )


async def _op_miner_setting(
    update, ctx, q, storage, current, view, parts, spec
):
    login, field = parts[1], parts[2]
    if field not in spec.allowed_actions:
        await show(update, storage, 'miner:0', cfg.INVALID_SETTING)
        return
    try:
        await asyncio.to_thread(
            actions.toggle_miner_setting, storage, login, field
        )
        await show(
            update, storage, 'minerch:' + login, cfg.MINER_SETTING_SAVED
        )
    except (StopIteration, miner.Problem) as error:
        await show(
            update, storage, 'miner:0',
            cfg.MINER_SETTING_FAILED_PREFIX
            + getattr(error, 'msg', str(error)),
        )


async def _op_miner_delete(
    update, ctx, q, storage, current, view, parts, spec
):
    login = parts[1]
    try:
        await asyncio.to_thread(
            actions.delete_miner_channel, storage, login
        )
        await show(
            update, storage, 'miner:0',
            cfg.MINER_CHANNEL_DELETED.format(login=login),
        )
    except miner.Problem as error:
        await show(
            update, storage, 'miner:0',
            cfg.MINER_CHANNEL_DELETE_FAILED_PREFIX + error.msg,
        )


async def _op_list_move(update, ctx, q, storage, current, view, parts, spec):
    login, target = parts[1], parts[2]
    try:
        await asyncio.to_thread(
            actions.move_list_entry, storage, login, target
        )
        await show(
            update, storage, 'lists:' + target + ':0',
            cfg.MOVE_DONE.format(login=login, target=target),
        )
    except miner.Problem as error:
        await show(
            update, storage,
            'listitem:' + ('white' if target == 'black' else 'black')
            + ':' + login,
            cfg.MOVE_FAILED_PREFIX + error.msg,
        )


async def _op_list_delete(update, ctx, q, storage, current, view, parts, spec):
    login = parts[1]
    try:
        await asyncio.to_thread(
            actions.delete_list_entry, storage, login
        )
        await show(
            update, storage, 'home:0',
            cfg.LIST_ITEM_DELETED.format(login=login),
        )
    except miner.Problem as error:
        await show(
            update, storage, 'home:0',
            cfg.LIST_ITEM_DELETE_FAILED_PREFIX + error.msg,
        )


async def _op_refresh(update, ctx, q, storage, current, view, parts, spec):
    seq, before = await asyncio.to_thread(
        actions.request_refresh, storage
    )
    await q.edit_message_text(cfg.REFRESH_STARTED)
    finished = None
    for _ in range(REFRESH_POLL_ATTEMPTS):
        await asyncio.sleep(REFRESH_POLL_SECONDS)
        finished = await asyncio.to_thread(
            actions.refresh_status, storage, seq, before
        )
        if finished is not None:
            break
    result = finished if finished is not None else cfg.REFRESH_NO_RESPONSE
    await show(
        update, storage,
        'diagnostics' if spec.op == 'refreshdiag' else 'home:0',
        result,
    )


async def _op_legacy_all(
    update, ctx, q, storage, current, view, parts, spec
):
    await show(
        update, storage, 'settings', cfg.OLD_ALL_BUTTONS_NOTICE
    )


async def _op_toggle_global(
    update, ctx, q, storage, current, view, parts, spec
):
    await asyncio.to_thread(
        actions.toggle_global_setting, storage, spec.op
    )
    await show(update, storage, 'settings')


async def _op_channel_mode(
    update, ctx, q, storage, current, view, parts, spec
):
    if (
        len(parts) != 4
        or parts[2] not in spec.allowed_actions
        or parts[3] not in spec.allowed_values
    ):
        await show(update, storage, 'home:0', cfg.INVALID_SETTING)
        return
    found = await asyncio.to_thread(
        actions.set_channel_mode_by_row, storage,
        int(parts[1]), parts[2], parts[3],
    )
    if not found:
        await show(update, storage, 'home:0', cfg.CHANNEL_NOT_FOUND)
        return
    await show(
        update, storage, f'chsettings:{parts[1]}', cfg.SETTING_SAVED
    )


async def _op_channel_settings_hint(
    update, ctx, q, storage, current, view, parts, spec
):
    await show(
        update, storage, f'chsettings:{parts[1]}',
        cfg.CHOOSE_CHANNEL_OR_GENERAL,
    )


async def _op_archive_prepare(
    update, ctx, q, storage, current, view, parts, spec
):
    await asyncio.to_thread(
        actions.prepare_archive_confirmation, storage
    )
    await show(update, storage, 'deleteconfirm')


async def _op_archive_confirm(
    update, ctx, q, storage, current, view, parts, spec
):
    token = parts[1] if len(parts) > 1 else ''
    notice = await asyncio.to_thread(
        actions.confirm_archive_delete, storage, token
    )
    await show(update, storage, 'settings', notice)


async def _op_toggle_reward(
    update, ctx, q, storage, current, view, parts, spec
):
    reward_row = int(parts[1])
    page = int(parts[2])
    target_view, notice = await asyncio.to_thread(
        actions.toggle_reward_by_row, storage, reward_row, page
    )
    await show(update, storage, target_view, notice)


async def _op_channel_alerts(
    update, ctx, q, storage, current, view, parts, spec
):
    row = int(parts[1])
    helper = (
        actions.toggle_channel_alerts_by_row if spec.op == 'alerts'
        else actions.clear_channel_watches_by_row
    )
    found = await asyncio.to_thread(helper, storage, row)
    if not found:
        await show(update, storage, 'home:0', cfg.CHANNEL_NOT_FOUND)
        return
    await show(update, storage, f'chsettings:{parts[1]}')


CALLBACK_HANDLERS = {
    'noop': _op_noop,
    'show_view': _op_show_view,
    'prompt': _op_prompt,
    'profile_switch': _op_profile_switch,
    'profile_delete': _op_profile_delete,
    'miner_restart': _op_miner_restart,
    'miner_setting': _op_miner_setting,
    'miner_delete': _op_miner_delete,
    'list_move': _op_list_move,
    'list_delete': _op_list_delete,
    'refresh': _op_refresh,
    'legacy_all': _op_legacy_all,
    'toggle_global': _op_toggle_global,
    'channel_mode': _op_channel_mode,
    'channel_settings_hint': _op_channel_settings_hint,
    'archive_prepare': _op_archive_prepare,
    'archive_confirm': _op_archive_confirm,
    'toggle_reward': _op_toggle_reward,
    'channel_alerts': _op_channel_alerts,
}


async def callback(update, ctx):
    q = update.callback_query
    owner = ctx.bot_data.get('owner')
    if not allowed(update, owner):
        await q.answer(cfg.ACCESS_DENIED, show_alert=True)
        return
    storage = ctx.bot_data['storage']
    await q.answer()
    view, tag = ui.split_callback(q.data)
    parts = view.split(':')
    spec = operations.callback_op(parts[0])
    try:
        current = await asyncio.to_thread(profiles.active_id)
        if (
            spec.scoped and current is not None
            and (not tag or tag != ui.base36(current))
        ):
            await show(update, storage, 'home:0', cfg.PROFILE_CHANGED_REOPEN)
            return
        await CALLBACK_HANDLERS[spec.handler](
            update, ctx, q, storage, current, view, parts, spec
        )
    except (ValueError, IndexError):
        await show(update, storage, 'home:0', cfg.INVALID_ACTION)


# --- Deferred text flows ---------------------------------------------------

async def _flow_profile_create(update, ctx, storage, flow, text):
    try:
        await asyncio.to_thread(actions.profile_create, storage, text)
        ctx.user_data.pop('await_profile_create', None)
        ctx.user_data.pop('channel_action_profile', None)
        await show(update, storage, 'profiles:0', cfg.PROFILE_CREATED)
    except miner.Problem as error:
        await update.message.reply_text(
            error.msg + cfg.PROFILE_TRY_AGAIN_SUFFIX
        )


async def _flow_profile_rename(update, ctx, storage, flow, text):
    try:
        await asyncio.to_thread(
            actions.profile_rename, storage,
            ctx.user_data['await_profile_rename'], text,
        )
        ctx.user_data.pop('await_profile_rename', None)
        ctx.user_data.pop('channel_action_profile', None)
        await show(update, storage, 'profiles:0', cfg.PROFILE_RENAMED)
    except miner.Problem as error:
        await update.message.reply_text(
            error.msg + cfg.PROFILE_TRY_AGAIN_SUFFIX
        )


async def _flow_miner_add(update, ctx, storage, flow, text):
    ctx.user_data.pop('await_miner_add', None)
    try:
        login = await asyncio.to_thread(
            actions.add_miner_channel, storage, text
        )
        await update.message.reply_text(
            cfg.MINER_ADDED.format(login=login),
            reply_markup=M([[
                B(cfg.BTN_MINER, callback_data='miner:0')
            ], [
                B(cfg.BTN_RESTART_MINER, callback_data='mrestart')
            ]]),
        )
    except miner.Problem as error:
        await update.message.reply_text(
            cfg.MINER_ADD_FAILED_PREFIX + error.msg
        )


async def _flow_miner_rename(update, ctx, storage, flow, text):
    old = ctx.user_data.pop('await_miner_rename')
    try:
        login = await asyncio.to_thread(
            actions.rename_miner_channel, storage, old, text
        )
        await update.message.reply_text(
            cfg.MINER_RENAMED.format(login=login)
        )
    except miner.Problem as error:
        await update.message.reply_text(
            cfg.MINER_RENAME_FAILED_PREFIX + error.msg
        )


async def _flow_list_add(update, ctx, storage, flow, text):
    kind = ctx.user_data.pop('await_listadd')
    names = operations.PARSERS[flow.parser](text)
    if not names:
        await update.message.reply_text(cfg.LIST_EMPTY)
        return
    message = await asyncio.to_thread(
        actions.add_list_entries, storage, kind, names
    )
    await update.message.reply_text(message)


async def _flow_interval(update, ctx, storage, flow, text):
    seconds = operations.PARSERS[flow.parser](text)
    if seconds is None:
        await update.message.reply_text(cfg.INTERVAL_INVALID)
        return
    await asyncio.to_thread(actions.set_interval, storage, seconds)
    ctx.user_data.pop('await_interval', None)
    await show(update, storage, 'settings', cfg.INTERVAL_SAVED)


DEFERRED_HANDLERS = {
    'profile_create': _flow_profile_create,
    'profile_rename': _flow_profile_rename,
    'miner_add': _flow_miner_add,
    'miner_rename': _flow_miner_rename,
    'list_add': _flow_list_add,
    'interval': _flow_interval,
}


async def text_handler(update, ctx):
    owner = ctx.bot_data.get('owner')
    if not allowed(update, owner):
        return
    storage = ctx.bot_data['storage']
    text = update.message.text.strip()
    active = await asyncio.to_thread(profiles.active_id)
    if ui.deferred_action_stale(ctx.user_data, active):
        for key in operations.STALE_CLEAR_KEYS:
            ctx.user_data.pop(key, None)
        await show(
            update, storage, 'home:0', cfg.PROFILE_CHANGED_RESTART
        )
        return
    for flow in operations.DEFERRED_FLOWS:
        if not ctx.user_data.get(flow.key):
            continue
        await DEFERRED_HANDLERS[flow.handler](
            update, ctx, storage, flow, text
        )
        return


async def notifications(app):
    """Deliver outbox items with an explicit claim, so a crash cannot lose them.

    Delivery is at-least-once: a claim older than the timeout is reset to
    pending and the message may be sent again if the process died between the
    Telegram call and marking the row delivered.
    """
    storage = app.bot_data['storage']
    owner = app.bot_data['owner']
    while True:
        item = None
        try:
            item = await asyncio.to_thread(
                actions.claim_notification, storage, time.time(),
                actions.NOTIFY_CLAIM_TIMEOUT,
            )
            if item:
                await app.bot.send_message(
                    chat_id=owner,
                    text=item['message'].removesuffix(
                        cfg.LEGACY_NOTIFICATION_SUFFIX
                    ),
                )
                await _mark_delivered(storage, item)
            else:
                await asyncio.sleep(2)
        except (TelegramError, OSError):
            logging.warning(cfg.LOG_NOTIFY_SEND_FAILED)
            if item:
                try:
                    await asyncio.to_thread(
                        actions.release_notification, storage, item
                    )
                except Exception:
                    logging.error(cfg.LOG_NOTIFY_QUEUE_ERROR)
            await asyncio.sleep(30)
        except Exception:
            logging.error(cfg.LOG_NOTIFY_QUEUE_ERROR)
            await asyncio.sleep(30)


async def _mark_delivered(storage, item):
    """Remove a claimed row after the send, retrying ordinary DB failures."""
    for attempt in range(NOTIFY_DB_RETRIES):
        try:
            await asyncio.to_thread(
                actions.confirm_notification, storage, item
            )
            return
        except sqlite3.Error:
            if attempt == NOTIFY_DB_RETRIES - 1:
                # Leave the row claimed; the stale reset retries it.
                logging.warning(cfg.LOG_NOTIFY_DB_FAILED)
                return
            await asyncio.sleep(.2 + .1 * attempt)


async def post_init(app):
    app.bot_data['task'] = asyncio.create_task(notifications(app))


async def post_shutdown(app):
    app.bot_data['task'].cancel()
    try:
        await app.bot_data['task']
    except asyncio.CancelledError:
        pass


async def error_handler(update, context):
    error = context.error
    logging.error(cfg.LOG_TELEGRAM_HANDLER_ERROR,exc_info=error)
    owner = context.bot_data.get('owner') if context.bot_data else None
    if not (update and allowed(update, owner) and update.effective_message):
        return
    message = update.effective_message
    try:
        if error is None:
            await message.reply_text(cfg.GENERIC_ERROR)
            return
        report = ui.error_report(error)
        text = cfg.GENERIC_ERROR_REASON.format(reason=report)
        if ui.message_fits(text):
            await message.reply_text(text)
            return
        # Telegram rejects longer messages; the report is never cut, it is attached.
        await message.reply_text(cfg.GENERIC_ERROR_ATTACHED)
        details = ''.join(traceback.format_exception(error)).encode('utf-8')
        await message.reply_document(io.BytesIO(details), filename='error.txt')
    except TelegramError as reply_error:
        logging.warning(cfg.LOG_TELEGRAM_REPLY_FAILED, exc_info=reply_error)


def main():
    os.umask(0o077)
    token = runtime.env_required('BOT_TOKEN')
    owner = int(runtime.env_required('TELEGRAM_USER_ID'))
    storage = Storage(runtime.bot_db())
    logging.basicConfig(
        level=logging.WARNING, format='%(levelname)s: %(message)s'
    )
    logging.getLogger('httpx').setLevel(logging.CRITICAL + 1)
    logging.getLogger('telegram').setLevel(logging.CRITICAL + 1)
    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.bot_data['storage'] = storage
    app.bot_data['owner'] = owner
    app.add_error_handler(error_handler)
    app.add_handler(CommandHandler('start', start))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler)
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
