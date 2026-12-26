"""Tests for the registry-driven Telegram adapter and its auth/async contract.

The Telegram runtime is not installed in the test environment, so the adapter
is loaded with fake ``telegram`` modules and the pure registry/parsers are
tested directly.
"""
import asyncio
import itertools
import os
import re
import types
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault('MINER_API_KEY', 'x' * 32)

from app import config as cfg
from app.interfaces.telegram import operations, ui
from app.services import miner, telegram_actions as actions
from tests import support

_ids = itertools.count(1)


class FakeBadRequest(Exception):
    pass


class FakeTelegramError(Exception):
    pass


class FakeButton:
    def __init__(self, text, callback_data=None, style=None):
        self.text = text
        self.callback_data = callback_data
        self.style = style


class FakeMarkup:
    def __init__(self, keyboard):
        self.keyboard = keyboard


class FakeUpdate:
    ALL_TYPES = ('all',)


class FakeFilter:
    def __and__(self, other):
        return self

    def __invert__(self):
        return self


class FakeFilters:
    TEXT = FakeFilter()
    COMMAND = FakeFilter()


class DummyHandler:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class FakeApplication:
    pass


def _fake_telegram_modules():
    telegram = types.ModuleType('telegram')
    telegram.InlineKeyboardButton = FakeButton
    telegram.InlineKeyboardMarkup = FakeMarkup
    telegram.Update = FakeUpdate
    error = types.ModuleType('telegram.error')
    error.BadRequest = FakeBadRequest
    error.TelegramError = FakeTelegramError
    telegram.error = error
    ext = types.ModuleType('telegram.ext')
    ext.Application = FakeApplication
    ext.CallbackQueryHandler = DummyHandler
    ext.CommandHandler = DummyHandler
    ext.MessageHandler = DummyHandler
    ext.filters = FakeFilters
    telegram.ext = ext
    return {
        'telegram': telegram,
        'telegram.error': error,
        'telegram.ext': ext,
    }


def load_main():
    return support.load_module_from_path(
        f'_telegram_main_test_{next(_ids)}',
        support.MAIN_TELEGRAM_PATH,
        _fake_telegram_modules(),
    )


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers = []
        self.edits = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))


class FakeMessage:
    def __init__(self, text):
        self.text = text
        self.replies = []
        self.documents = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append((text, reply_markup))

    async def reply_document(self, document, filename=None):
        self.documents.append((document, filename))


def make_update(
    user_id=1, chat_type='private', data=None, text=None, with_message=True
):
    query = FakeQuery(data) if data is not None else None
    message = FakeMessage(text) if text is not None else None
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type=chat_type),
        effective_message=message,
        message=message if with_message else None,
    )


def make_context(owner=1, storage=None, user_data=None):
    bot_data = {'owner': owner}
    if storage is not None:
        bot_data['storage'] = storage
    return SimpleNamespace(
        bot_data=bot_data,
        user_data={} if user_data is None else user_data,
    )


class RegistryTests(unittest.TestCase):
    def test_registry_covers_all_scoped_ops(self):
        scoped = {
            spec.op for spec in operations.CALLBACK_OPS_LIST if spec.scoped
        }
        self.assertEqual(scoped, set(ui.SCOPED_OPS))
        for op in ui.SCOPED_OPS:
            self.assertIn(op, operations.CALLBACK_OPS)

    def test_registry_ops_unique_and_handlers_present(self):
        names = [spec.op for spec in operations.CALLBACK_OPS_LIST]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(operations.CALLBACK_OPS))
        main = load_main()
        handlers = {spec.handler for spec in operations.CALLBACK_OPS_LIST}
        self.assertLessEqual(handlers, set(main.CALLBACK_HANDLERS))
        deferred = {flow.handler for flow in operations.DEFERRED_FLOWS}
        self.assertLessEqual(deferred, set(main.DEFERRED_HANDLERS))

    def test_registry_covers_callback_surface_and_global_actions(self):
        expected = {
            'noop', 'pa', 'pc', 'pr', 'pdc', 'mineradd', 'mrename',
            'mdel', 'mset', 'mrestart', 'listadd', 'move', 'listdel',
            'interval', 'refresh', 'refreshdiag', 'allalerts',
            'allretention', 'allaggregate', 'chmode', 'retainchannel',
            'aggregatechannel', 'deleteconfirm', 'delete', 'toggle',
            'alerts', 'clear',
        }
        self.assertLessEqual(expected, set(operations.CALLBACK_OPS))
        for op in actions.GLOBAL_ACTION_KEYS:
            self.assertIn(op, operations.CALLBACK_OPS)
            self.assertEqual(
                operations.CALLBACK_OPS[op].handler, 'toggle_global'
            )

    def test_prompt_ops_reference_deferred_flows(self):
        for spec in operations.CALLBACK_OPS_LIST:
            if spec.flow != 'prompt':
                continue
            self.assertIn(spec.deferred_key, operations.DEFERRED_BY_KEY)
            self.assertTrue(spec.prompt)
            self.assertTrue(spec.deferred_value)
        for key in ui.DEFERRED_KEYS:
            self.assertIn(key, operations.DEFERRED_BY_KEY)
        self.assertIn('await_interval', operations.DEFERRED_BY_KEY)

    def test_clear_keys_match_start_and_stale_contracts(self):
        self.assertLessEqual(
            set(ui.DEFERRED_KEYS) | {'channel_action_profile'},
            set(operations.START_CLEAR_KEYS),
        )
        self.assertIn('await_interval', operations.START_CLEAR_KEYS)
        self.assertEqual(
            operations.STALE_CLEAR_KEYS,
            (*ui.DEFERRED_KEYS, 'channel_action_profile'),
        )
        self.assertNotIn('await_interval', operations.STALE_CLEAR_KEYS)

    def test_channel_mode_registry_matches_main_contract(self):
        spec = operations.CALLBACK_OPS['chmode']
        self.assertEqual(
            set(spec.allowed_actions),
            {'retention', 'aggregate_shortage', 'online_only'},
        )
        self.assertEqual(
            set(spec.allowed_values), {'inherit', 'yes', 'no'}
        )


class ParserTests(unittest.TestCase):
    def test_parse_lines_strips_and_normalizes(self):
        self.assertEqual(
            operations.parse_lines(' @alpha \n\nbeta\n@gamma'),
            ['alpha', 'beta', 'gamma'],
        )
        self.assertEqual(operations.parse_lines(' \n '), [])

    def test_parse_interval_validates_bounds_and_ascii(self):
        self.assertEqual(
            operations.parse_interval(str(cfg.INTERVAL_MIN_SECONDS)),
            cfg.INTERVAL_MIN_SECONDS,
        )
        self.assertEqual(operations.parse_interval('45'), 45)
        self.assertEqual(
            operations.parse_interval(str(cfg.INTERVAL_MAX_SECONDS)),
            cfg.INTERVAL_MAX_SECONDS,
        )
        for bad in (
            '0', '-1', 'x', '2.5', '', ' ', '１',
            str(cfg.INTERVAL_MAX_SECONDS + 1),
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(operations.parse_interval(bad))

    def test_resolve_deferred_value(self):
        self.assertIs(
            operations.resolve_deferred_value('true', ['pc']), True
        )
        self.assertEqual(
            operations.resolve_deferred_value('arg1', ['listadd', 'white']),
            'white',
        )
        self.assertEqual(
            operations.resolve_deferred_value('int_arg1', ['pr', '2']), 2
        )
        with self.assertRaises(ValueError):
            operations.resolve_deferred_value('unknown', ['x'])
        with self.assertRaises(IndexError):
            operations.resolve_deferred_value('arg1', ['x'])


class SourceContractTests(unittest.TestCase):
    def setUp(self):
        self.source = support.read_source(
            'app/interfaces/telegram/main.py'
        )

    def test_callback_authenticates_before_storage_or_service_work(self):
        body = re.search(
            r'async def callback\(update, ctx\):(.*?)\n\n\n',
            self.source, re.S,
        ).group(1)
        auth = body.index('if not allowed(update, owner):')
        storage = body.index("ctx.bot_data['storage']")
        active = body.index('profiles.active_id')
        dispatch = body.index('CALLBACK_HANDLERS[spec.handler]')
        self.assertLess(auth, storage)
        self.assertLess(storage, active)
        self.assertLess(active, dispatch)
        self.assertIn('cfg.ACCESS_DENIED', body[auth:storage])

    def test_text_and_start_authenticate_before_storage(self):
        for name in ('start', 'text_handler'):
            with self.subTest(name=name):
                body = re.search(
                    rf'async def {name}\(update, ctx\):(.*?)\n\n\n',
                    self.source, re.S,
                ).group(1)
                self.assertLess(
                    body.index('if not allowed(update, owner):'),
                    body.index("ctx.bot_data['storage']"),
                )

    def test_no_profile_lock_around_network_or_polling_in_adapter(self):
        for forbidden in ('profiles.lock', 'fcntl', '_serialized'):
            self.assertNotIn(forbidden, self.source)
        # The adapter never acquires a lock of its own; service calls and
        # Telegram network answers are awaited outside any lock block.
        self.assertNotRegex(self.source, r'\block\(')
        # Notification backoff and refresh polling are awaits, not blocking
        # sleeps; blocking service/render work goes through to_thread.
        self.assertNotIn('time.sleep(', self.source)
        self.assertIn('await asyncio.sleep(', self.source)

    def test_show_renders_through_to_thread_before_network(self):
        body = re.search(
            r'async def _render_view\(storage, view\):(.*?)\n\n\n',
            self.source, re.S,
        ).group(1)
        self.assertIn('asyncio.to_thread(actions.render', body)
        self.assertIn('asyncio.to_thread(profiles.active_id)', body)


class AdapterBehaviorTests(unittest.TestCase):
    def test_unauthorized_callback_denied_before_storage_or_actions(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=2, data='ma:1')
        ctx = make_context(owner=1, storage=storage)
        with mock.patch.object(
            main.profiles, 'active_id',
            side_effect=AssertionError('active_id must not run'),
        ), mock.patch.object(
            main.actions, 'render',
            side_effect=AssertionError('render must not run'),
        ), mock.patch.object(
            main.actions, 'profile_switch',
            side_effect=AssertionError('action must not run'),
        ):
            asyncio.run(main.callback(update, ctx))
        self.assertEqual(
            update.callback_query.answers,
            [((cfg.ACCESS_DENIED,), {'show_alert': True})],
        )
        self.assertEqual(update.callback_query.edits, [])

    def test_unauthorized_callback_works_without_storage_key(self):
        main = load_main()
        update = make_update(user_id=2, data='pc')
        ctx = make_context(owner=1)
        asyncio.run(main.callback(update, ctx))
        self.assertEqual(
            update.callback_query.answers,
            [((cfg.ACCESS_DENIED,), {'show_alert': True})],
        )

    def test_unauthorized_text_and_start_do_no_storage_work(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=2, text='hello', with_message=False)
        ctx = make_context(owner=1)
        with mock.patch.object(
            main.profiles, 'active_id',
            side_effect=AssertionError('active_id must not run'),
        ), mock.patch.object(
            main.actions, 'render',
            side_effect=AssertionError('render must not run'),
        ):
            asyncio.run(main.text_handler(update, ctx))
            asyncio.run(main.start(update, ctx))
        self.assertIsNotNone(storage)

    def test_prompt_callback_sets_deferred_key_and_context(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, data='mineradd|1')
        ctx = make_context(owner=1, storage=storage)
        with mock.patch.object(main.profiles, 'active_id', return_value=1):
            asyncio.run(main.callback(update, ctx))
        self.assertEqual(update.callback_query.answers, [((), {})])
        self.assertEqual(
            update.callback_query.edits, [(cfg.MINER_ADD_PROMPT, None)]
        )
        self.assertEqual(
            ctx.user_data,
            {'await_miner_add': True, 'channel_action_profile': 1},
        )

    def test_scoped_callback_with_stale_tag_reopens_home(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, data='pa:2|0')
        ctx = make_context(owner=1, storage=storage)
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'render', return_value=('home text', [])
        ) as render, mock.patch.object(
            main.actions, 'profile_switch',
            side_effect=AssertionError('stale action must not run'),
        ):
            asyncio.run(main.callback(update, ctx))
        render.assert_called_once_with(storage, 'home:0')
        text, _markup = update.callback_query.edits[-1]
        self.assertIn(cfg.PROFILE_CHANGED_REOPEN, text)

    def test_unknown_callback_renders_home(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, data='unknown:0')
        ctx = make_context(owner=1, storage=storage)
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'render', return_value=('home text', [])
        ) as render:
            asyncio.run(main.callback(update, ctx))
        render.assert_called_once_with(storage, 'home:0')

    def test_invalid_action_reports_invalid_action_notice(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, data='pa:notint|1')
        ctx = make_context(owner=1, storage=storage)
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'render', return_value=('home text', [])
        ), mock.patch.object(
            main.actions, 'profile_switch',
            side_effect=AssertionError('invalid int must not reach service'),
        ):
            asyncio.run(main.callback(update, ctx))
        text, _markup = update.callback_query.edits[-1]
        self.assertIn(cfg.INVALID_ACTION, text)

    def test_deferred_lines_flow_calls_service_and_replies(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, text='@alpha\n beta')
        ctx = make_context(
            owner=1, storage=storage,
            user_data={'await_listadd': 'white', 'channel_action_profile': 1},
        )
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'add_list_entries', return_value='added'
        ) as add:
            asyncio.run(main.text_handler(update, ctx))
        add.assert_called_once_with(storage, 'white', ['alpha', 'beta'])
        self.assertEqual(
            update.message.replies, [('added', None)]
        )
        self.assertNotIn('await_listadd', ctx.user_data)
        self.assertEqual(ctx.user_data['channel_action_profile'], 1)

    def test_stale_deferred_flow_clears_contract_keys_only(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, text='hello')
        ctx = make_context(
            owner=1, storage=storage,
            user_data={
                'await_profile_create': True,
                'await_miner_add': True,
                'await_interval': True,
                'channel_action_profile': 2,
            },
        )
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'render', return_value=('home text', [])
        ):
            asyncio.run(main.text_handler(update, ctx))
        self.assertEqual(ctx.user_data, {'await_interval': True})
        text, _markup = update.message.replies[-1]
        self.assertIn(cfg.PROFILE_CHANGED_RESTART, text)

    def test_interval_flow_validates_and_saves(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, text='0')
        ctx = make_context(
            owner=1, storage=storage,
            user_data={'await_interval': True},
        )
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'set_interval',
            side_effect=AssertionError('invalid interval must not save'),
        ):
            asyncio.run(main.text_handler(update, ctx))
        self.assertEqual(
            update.message.replies, [(cfg.INTERVAL_INVALID, None)]
        )
        self.assertTrue(ctx.user_data.get('await_interval'))

        update = make_update(user_id=1, text='15')
        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'set_interval'
        ) as set_interval, mock.patch.object(
            main.actions, 'render', return_value=('settings text', [])
        ):
            asyncio.run(main.text_handler(update, ctx))
        set_interval.assert_called_once_with(storage, 15)
        self.assertNotIn('await_interval', ctx.user_data)
        text, _markup = update.message.replies[-1]
        self.assertIn(cfg.INTERVAL_SAVED, text)

    def test_restart_calls_service_in_thread_without_adapter_lock(self):
        main = load_main()
        storage = object()
        update = make_update(user_id=1, data='mrestart')
        ctx = make_context(owner=1, storage=storage)
        order = []

        def restart(target):
            order.append(('restart', target))

        def render(target, view):
            order.append(('render', view))
            return 'miner text', []

        with mock.patch.object(
            main.profiles, 'active_id', return_value=1
        ), mock.patch.object(
            main.actions, 'restart_miner', side_effect=restart
        ), mock.patch.object(
            main.actions, 'render', side_effect=render
        ):
            asyncio.run(main.callback(update, ctx))
        self.assertEqual(order[0], ('restart', storage))
        self.assertEqual(order[1], ('render', 'miner:0'))

    def test_error_handler_rejects_unrelated_user_before_reply(self):
        main = load_main()
        update = make_update(user_id=2, text=None)
        update.effective_message = FakeMessage('')
        ctx = SimpleNamespace(
            error=ValueError('x'), bot_data={'owner': 1}
        )
        with mock.patch.object(main.logging, 'error'):
            asyncio.run(main.error_handler(update, ctx))
        self.assertEqual(update.effective_message.replies, [])
        self.assertEqual(update.effective_message.documents, [])

    def test_error_handler_attaches_long_report(self):
        main = load_main()
        update = make_update(user_id=1)
        message = FakeMessage('')
        update.effective_message = message
        error = ValueError('x' * (ui.MAX_MESSAGE_UNITS + 100))
        ctx = SimpleNamespace(error=error, bot_data={'owner': 1})
        with mock.patch.object(main.logging, 'error') as log:
            asyncio.run(main.error_handler(update, ctx))
        self.assertTrue(log.called)
        self.assertEqual(
            message.replies, [(cfg.GENERIC_ERROR_ATTACHED, None)]
        )
        self.assertEqual(len(message.documents), 1)
        self.assertEqual(message.documents[0][1], 'error.txt')


if __name__ == '__main__':
    unittest.main()
