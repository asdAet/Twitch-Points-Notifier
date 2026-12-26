"""Tests for bootstrap env filtering, import safety and coordinated cleanup."""
import builtins
import contextlib
import importlib
import io
import os
import signal
import subprocess
import sys
import types
import unittest
from unittest import mock

from app import config as cfg
from app.bootstrap import env as bootstrap_env
import app.infrastructure.storage as storage_module
import app.services as services_package


FULL_ENV = {
    'PATH': '/usr/local/bin:/usr/bin',
    'HOME': '/root',
    'LANG': 'C.UTF-8',
    'LC_ALL': 'C.UTF-8',
    'TZ': 'UTC',
    'PYTHONUNBUFFERED': '1',
    'PYTHONDONTWRITEBYTECODE': '1',
    'SSL_CERT_FILE': '/etc/ssl/cert.pem',
    'REQUESTS_CA_BUNDLE': '/etc/ssl/cert.pem',
    'CURL_CA_BUNDLE': '/etc/ssl/cert.pem',
    'HTTP_PROXY': 'http://proxy:8080',
    'HTTPS_PROXY': 'http://proxy:8443',
    'ALL_PROXY': 'http://proxy:1080',
    'NO_PROXY': 'localhost,127.0.0.1',
    'BOT_TOKEN': '123:secret-token',
    'TELEGRAM_USER_ID': '42',
    'MINER_API_KEY': 'k' * 32,
    'BOT_DB': '/data/bot.sqlite3',
    'MINER_CONFIG': '/miner-config/run.py',
    'MINER_CONTAINER': 'miner',
    'MINER_LOG_PATH': '/usr/src/app/logs',
    'LOG_RETENTION_DAYS': '1',
    'MINER_SYNC_INTERVAL': '30',
    'UNRELATED': 'should-not-leak',
}

BASE_KEYS = {
    'PATH', 'HOME', 'LANG', 'LC_ALL', 'TZ', 'PYTHONUNBUFFERED',
    'PYTHONDONTWRITEBYTECODE', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE',
    'CURL_CA_BUNDLE', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
}

FORBIDDEN_BOOTSTRAP_IMPORTS = (
    'app.infrastructure.storage',
    'app.services.profiles',
)


def guarded_import(real_import, import_name, globals=None, locals=None,
                   fromlist=(), level=0):
    targets = [import_name]
    if fromlist:
        targets.extend(import_name + '.' + str(item) for item in fromlist)
    for target in targets:
        if any(target == bad or target.startswith(bad + '.')
               for bad in FORBIDDEN_BOOTSTRAP_IMPORTS):
            raise AssertionError('unexpected bootstrap import: ' + target)
    return real_import(import_name, globals, locals, fromlist, level)


def load_clean_bootstrap(name):
    """Import launcher/supervisor only while process side effects are blocked."""
    real_import = builtins.__import__

    def import_guard(import_name, globals=None, locals=None,
                     fromlist=(), level=0):
        return guarded_import(
            real_import, import_name, globals, locals, fromlist, level
        )

    with mock.patch.object(
            subprocess, 'Popen',
            side_effect=AssertionError('Popen called during import')), \
            mock.patch.object(
                os, 'umask',
                side_effect=AssertionError('umask called during import')), \
            mock.patch.object(
                signal, 'signal',
                side_effect=AssertionError('signal called during import')), \
            mock.patch(
                'time.sleep',
                side_effect=AssertionError('sleep called during import')), \
            mock.patch.object(
                builtins, '__import__', side_effect=import_guard):
        return importlib.import_module(name)


def current_umask():
    value = os.umask(0o022)
    os.umask(value)
    return value


class FakeProcess:
    def __init__(self, poll_value=0, wait_timeouts=0):
        self.poll_value = poll_value
        self.wait_timeouts = wait_timeouts
        self.terminated = 0
        self.killed = 0
        self.wait_calls = []

    def poll(self):
        return self.poll_value

    def terminate(self):
        self.terminated += 1

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if timeout is not None and self.wait_timeouts:
            self.wait_timeouts -= 1
            raise subprocess.TimeoutExpired('fake-process', timeout)
        return 0


@contextlib.contextmanager
def fake_profiles_module(events):
    fake = types.ModuleType('app.services.profiles')

    @contextlib.contextmanager
    def lock():
        events.append('lock_enter')
        try:
            yield
        finally:
            events.append('lock_exit')

    def recover():
        events.append('recover')

    fake.lock = lock
    fake.recover = recover
    with mock.patch.dict(sys.modules, {'app.services.profiles': fake}), \
            mock.patch.object(
                services_package, 'profiles', fake, create=True):
        yield fake


class EnvFilteringTests(unittest.TestCase):
    def test_env_filtering_drops_secrets_by_allowlist(self):
        launcher = load_clean_bootstrap('app.bootstrap.launcher')
        supervisor = load_clean_bootstrap('app.bootstrap.supervisor')
        source = dict(FULL_ENV)
        snapshot = dict(source)

        collector_env = bootstrap_env.filtered_env(
            launcher.COLLECTOR_ENV, source
        )
        self.assertTrue(BASE_KEYS.issubset(collector_env))
        self.assertEqual(
            collector_env['BOT_DB'], FULL_ENV['BOT_DB'])
        self.assertEqual(collector_env['MINER_CONTAINER'], 'miner')
        self.assertEqual(collector_env['LOG_RETENTION_DAYS'], '1')
        for secret in (
                'BOT_TOKEN', 'TELEGRAM_USER_ID', 'MINER_API_KEY',
                'MINER_CONFIG', 'MINER_LOG_PATH', 'MINER_SYNC_INTERVAL',
                'UNRELATED'):
            self.assertNotIn(secret, collector_env)

        bot_env = bootstrap_env.filtered_env(launcher.BOT_ENV, source)
        self.assertTrue(BASE_KEYS.issubset(bot_env))
        for key in (
                'BOT_TOKEN', 'TELEGRAM_USER_ID', 'BOT_DB', 'MINER_CONFIG',
                'MINER_CONTAINER', 'LOG_RETENTION_DAYS',
                'MINER_SYNC_INTERVAL'):
            self.assertEqual(bot_env[key], FULL_ENV[key])
        self.assertNotIn('MINER_API_KEY', bot_env)
        self.assertNotIn('MINER_LOG_PATH', bot_env)
        self.assertNotIn('UNRELATED', bot_env)

        api_env = bootstrap_env.filtered_env(
            supervisor.MINER_API_ENV, source
        )
        self.assertTrue(BASE_KEYS.issubset(api_env))
        for key in (
                'MINER_API_KEY', 'BOT_DB', 'MINER_CONFIG',
                'MINER_CONTAINER', 'LOG_RETENTION_DAYS',
                'MINER_SYNC_INTERVAL'):
            self.assertEqual(api_env[key], FULL_ENV[key])
        self.assertNotIn('BOT_TOKEN', api_env)
        self.assertNotIn('TELEGRAM_USER_ID', api_env)
        self.assertNotIn('MINER_LOG_PATH', api_env)
        self.assertNotIn('UNRELATED', api_env)

        self.assertEqual(source, snapshot)
        self.assertIn('PATH', bootstrap_env.BASE_ENV_PREFIXES)
        self.assertIn('SSL_', bootstrap_env.BASE_ENV_PREFIXES)
        self.assertIn('http_proxy', bootstrap_env.BASE_ENV_PREFIXES)

    def test_filtered_env_defaults_to_process_environment(self):
        with mock.patch.dict(
                os.environ,
                {'BOT_DB': '/tmp/env.sqlite3', 'BOT_TOKEN': 'secret',
                 'PATH': '/bin'},
                clear=True):
            self.assertEqual(
                bootstrap_env.filtered_env(['BOT_DB']),
                {'BOT_DB': '/tmp/env.sqlite3', 'PATH': '/bin'},
            )
            self.assertEqual(
                bootstrap_env.filtered_env([], FULL_ENV),
                {key: FULL_ENV[key] for key in BASE_KEYS},
            )

    def test_filtered_env_accepts_iterables(self):
        filtered = bootstrap_env.filtered_env(
            (name for name in ('BOT_DB', 'MINER_CONTAINER')),
            {'BOT_DB': '/db', 'MINER_CONTAINER': 'miner',
             'BOT_TOKEN': 'secret', 'LC_ALL': 'C'},
        )
        self.assertEqual(
            filtered,
            {'BOT_DB': '/db', 'MINER_CONTAINER': 'miner', 'LC_ALL': 'C'},
        )


class BootstrapImportTests(unittest.TestCase):
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_import_has_no_process_or_signal_side_effects(self):
        launcher = load_clean_bootstrap('app.bootstrap.launcher')
        supervisor = load_clean_bootstrap('app.bootstrap.supervisor')
        sigterm_before = signal.getsignal(signal.SIGTERM)
        sigint_before = signal.getsignal(signal.SIGINT)
        umask_before = current_umask()
        real_import = builtins.__import__

        def import_guard(import_name, globals=None, locals=None,
                         fromlist=(), level=0):
            return guarded_import(
                real_import, import_name, globals, locals, fromlist, level
            )

        popen_mock = mock.Mock(
            side_effect=AssertionError('Popen called during import'))
        umask_mock = mock.Mock(
            side_effect=AssertionError('umask called during import'))
        signal_mock = mock.Mock(
            side_effect=AssertionError('signal called during import'))
        sleep_mock = mock.Mock(
            side_effect=AssertionError('sleep called during import'))

        with mock.patch.dict(os.environ, FULL_ENV, clear=True), \
                mock.patch.object(subprocess, 'Popen', popen_mock), \
                mock.patch.object(os, 'umask', umask_mock), \
                mock.patch.object(signal, 'signal', signal_mock), \
                mock.patch('time.sleep', sleep_mock), \
                mock.patch.object(
                    builtins, '__import__', side_effect=import_guard):
            reloaded_launcher = importlib.reload(launcher)
            reloaded_supervisor = importlib.reload(supervisor)

        popen_mock.assert_not_called()
        umask_mock.assert_not_called()
        signal_mock.assert_not_called()
        sleep_mock.assert_not_called()
        self.assertEqual(signal.getsignal(signal.SIGTERM), sigterm_before)
        self.assertEqual(signal.getsignal(signal.SIGINT), sigint_before)
        self.assertEqual(current_umask(), umask_before)
        self.assertFalse(hasattr(reloaded_launcher, 'children'))
        for attr in ('children', 'stopping', 'result', 'BASE_ENV_PREFIXES'):
            self.assertFalse(hasattr(reloaded_supervisor, attr))
        self.assertFalse(hasattr(reloaded_launcher, 'BASE_ENV_PREFIXES'))
        self.assertTrue(callable(reloaded_launcher.main))
        self.assertTrue(callable(reloaded_supervisor.main))

    def test_entrypoints_have_main_guards(self):
        for filename in ('launcher.py', 'supervisor.py'):
            path = os.path.join(
                self.ROOT, 'app', 'bootstrap', filename
            )
            with open(path, encoding='utf-8') as f:
                source = f.read()
            with self.subTest(filename=filename):
                self.assertIn(
                    "if __name__ == '__main__':\n    main()", source
                )


class SupervisorTests(unittest.TestCase):
    @contextlib.contextmanager
    def supervisor_runtime(self, supervisor, children, events=None, env=None,
                           sleep_side_effect=None):
        events = [] if events is None else events
        env = FULL_ENV if env is None else env
        storage_calls = []
        handlers = {}
        spawned = []

        def storage_factory(path):
            storage_calls.append(path)
            events.append(('storage', path))
            return object()

        def popen(*args, **kwargs):
            index = len(spawned)
            spawned.append((args, kwargs))
            events.append('spawn_launcher' if index == 0 else 'spawn_api')
            return children[index]

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            storage_mock = stack.enter_context(
                mock.patch.object(
                    storage_module, 'Storage', side_effect=storage_factory
                )
            )
            stack.enter_context(fake_profiles_module(events))
            stack.enter_context(
                mock.patch.object(
                    supervisor.signal, 'signal',
                    side_effect=lambda signum, handler: handlers.__setitem__(
                        signum, handler
                    ),
                )
            )
            stack.enter_context(
                mock.patch.object(supervisor.subprocess, 'Popen', new=popen)
            )
            sleep_mock = stack.enter_context(
                mock.patch.object(
                    supervisor.time, 'sleep', side_effect=sleep_side_effect
                )
            )
            umask_mock = stack.enter_context(
                mock.patch.object(supervisor.os, 'umask')
            )
            yield {
                'storage_mock': storage_mock,
                'storage_calls': storage_calls,
                'handlers': handlers,
                'spawned': spawned,
                'sleep': sleep_mock,
                'umask': umask_mock,
                'events': events,
            }

    def test_supervisor_migrates_and_recovers_before_spawn(self):
        supervisor = load_clean_bootstrap('app.bootstrap.supervisor')
        events = []
        launcher_child = FakeProcess(poll_value=0)
        api_child = FakeProcess(poll_value=0)
        env = dict(FULL_ENV)
        env['BOT_DB'] = '/tmp/custom-bot.sqlite3'

        with self.supervisor_runtime(
                supervisor, [launcher_child, api_child],
                events=events, env=env) as rt:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as ctx:
                    supervisor.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(
            out.getvalue().strip(), cfg.SUPERVISOR_STOPPED
        )
        rt['umask'].assert_called_once_with(0o077)
        self.assertEqual(
            rt['storage_calls'], ['/tmp/custom-bot.sqlite3']
        )
        event_names = [
            event[0] if isinstance(event, tuple) else event
            for event in events
        ]
        self.assertEqual(
            event_names,
            ['storage', 'lock_enter', 'recover', 'lock_exit',
             'spawn_launcher', 'spawn_api'],
        )
        self.assertEqual(len(rt['spawned']), 2)

        launcher_args, launcher_kwargs = rt['spawned'][0]
        self.assertEqual(
            launcher_args[0],
            [sys.executable, '-u', '-m', 'app.bootstrap.launcher'],
        )
        launcher_env = launcher_kwargs.get('env')
        if launcher_env is None:
            launcher_env = env
        self.assertEqual(
            launcher_env.get('BOT_TOKEN'), FULL_ENV['BOT_TOKEN']
        )
        self.assertNotIn('MINER_API_KEY', launcher_env)
        self.assertNotIn('MINER_LOG_PATH', launcher_env)

        api_args, api_kwargs = rt['spawned'][1]
        self.assertEqual(
            api_args[0],
            [sys.executable, '-u', '-m', 'app.interfaces.http.server'],
        )
        api_env = api_kwargs['env']
        self.assertEqual(api_env['BOT_DB'], '/tmp/custom-bot.sqlite3')
        self.assertEqual(api_env['MINER_API_KEY'], FULL_ENV['MINER_API_KEY'])
        self.assertIn('PATH', api_env)
        self.assertNotIn('BOT_TOKEN', api_env)
        self.assertNotIn('TELEGRAM_USER_ID', api_env)
        self.assertNotIn('UNRELATED', api_env)

        self.assertIn(signal.SIGTERM, rt['handlers'])
        self.assertIn(signal.SIGINT, rt['handlers'])

    def test_supervisor_storage_defaults_to_config_db(self):
        supervisor = load_clean_bootstrap('app.bootstrap.supervisor')
        env = dict(FULL_ENV)
        env.pop('BOT_DB', None)
        with self.supervisor_runtime(
                supervisor, [FakeProcess(0), FakeProcess(0)],
                env=env) as rt:
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit):
                    supervisor.main()
        self.assertEqual(rt['storage_calls'], [cfg.BOT_DB])

    def test_supervisor_cleanup_on_sigterm(self):
        supervisor = load_clean_bootstrap('app.bootstrap.supervisor')
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                slow_child = FakeProcess(poll_value=None, wait_timeouts=1)
                fast_child = FakeProcess(poll_value=None)
                with self.supervisor_runtime(
                        supervisor, [slow_child, fast_child]) as rt:
                    fired = [False]

                    def on_sleep(_seconds, signum=signum):
                        if not fired[0]:
                            fired[0] = True
                            rt['handlers'][signum](signum, None)

                    rt['sleep'].side_effect = on_sleep
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        with self.assertRaises(SystemExit) as ctx:
                            supervisor.main()

                self.assertEqual(ctx.exception.code, 0)
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(slow_child.terminated, 1)
                self.assertEqual(slow_child.killed, 1)
                self.assertEqual(slow_child.wait_calls, [12, None])
                self.assertEqual(fast_child.terminated, 1)
                self.assertEqual(fast_child.killed, 0)
                self.assertEqual(fast_child.wait_calls, [12])

    def test_supervisor_unexpected_child_exit_returns_one(self):
        supervisor = load_clean_bootstrap('app.bootstrap.supervisor')
        exited_child = FakeProcess(poll_value=0)
        running_child = FakeProcess(poll_value=None)
        with self.supervisor_runtime(
                supervisor, [exited_child, running_child]) as rt:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as ctx:
                    supervisor.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(out.getvalue().strip(), cfg.SUPERVISOR_STOPPED)
        self.assertEqual(exited_child.terminated, 0)
        self.assertEqual(exited_child.wait_calls, [12])
        self.assertEqual(running_child.terminated, 1)
        self.assertEqual(running_child.wait_calls, [12])
        self.assertEqual(len(rt['spawned']), 2)


class LauncherTests(unittest.TestCase):
    @contextlib.contextmanager
    def launcher_runtime(self, launcher, children, env=None,
                         sleep_side_effect=None):
        env = FULL_ENV if env is None else env
        handlers = {}
        spawned = []

        def popen(*args, **kwargs):
            spawned.append((args, kwargs))
            return children[len(spawned) - 1]

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(
                mock.patch.object(
                    launcher.signal, 'signal',
                    side_effect=lambda signum, handler: handlers.__setitem__(
                        signum, handler
                    ),
                )
            )
            stack.enter_context(
                mock.patch.object(launcher.subprocess, 'Popen', new=popen)
            )
            sleep_mock = stack.enter_context(
                mock.patch.object(
                    launcher.time, 'sleep', side_effect=sleep_side_effect
                )
            )
            umask_mock = stack.enter_context(
                mock.patch.object(launcher.os, 'umask')
            )
            yield {
                'handlers': handlers,
                'spawned': spawned,
                'sleep': sleep_mock,
                'umask': umask_mock,
            }

    def test_launcher_spawns_collector_and_bot_with_filtered_env(self):
        launcher = load_clean_bootstrap('app.bootstrap.launcher')
        collector_child = FakeProcess(poll_value=0)
        bot_child = FakeProcess(poll_value=0)
        with self.launcher_runtime(
                launcher, [collector_child, bot_child]) as rt:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as ctx:
                    launcher.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(
            out.getvalue().strip(), cfg.STARTER_PROCESS_EXITED
        )
        self.assertEqual(len(rt['spawned']), 2)

        collector_args, collector_kwargs = rt['spawned'][0]
        self.assertEqual(
            collector_args[0],
            [sys.executable, '-u', '-m', 'app.services.collector'],
        )
        collector_env = collector_kwargs['env']
        self.assertTrue(BASE_KEYS.issubset(collector_env))
        for key in (
                'BOT_DB', 'MINER_CONTAINER', 'LOG_RETENTION_DAYS'):
            self.assertEqual(collector_env[key], FULL_ENV[key])
        for leaked in (
                'BOT_TOKEN', 'TELEGRAM_USER_ID', 'MINER_API_KEY',
                'MINER_CONFIG', 'MINER_LOG_PATH', 'MINER_SYNC_INTERVAL',
                'UNRELATED'):
            self.assertNotIn(leaked, collector_env)

        bot_args, bot_kwargs = rt['spawned'][1]
        self.assertEqual(
            bot_args[0],
            [sys.executable, '-u', '-m', 'app.interfaces.telegram.main'],
        )
        bot_env = bot_kwargs['env']
        self.assertTrue(BASE_KEYS.issubset(bot_env))
        for key in (
                'BOT_TOKEN', 'TELEGRAM_USER_ID', 'BOT_DB', 'MINER_CONFIG',
                'MINER_CONTAINER', 'LOG_RETENTION_DAYS',
                'MINER_SYNC_INTERVAL'):
            self.assertEqual(bot_env[key], FULL_ENV[key])
        self.assertNotIn('MINER_API_KEY', bot_env)
        self.assertNotIn('MINER_LOG_PATH', bot_env)
        self.assertNotIn('UNRELATED', bot_env)

        self.assertEqual(collector_child.terminated, 0)
        self.assertEqual(collector_child.wait_calls, [10])
        self.assertEqual(bot_child.terminated, 0)
        self.assertEqual(bot_child.wait_calls, [10])
        rt['umask'].assert_called_once_with(0o077)
        self.assertIn(signal.SIGTERM, rt['handlers'])
        self.assertIn(signal.SIGINT, rt['handlers'])

    def test_launcher_sigterm_cleanup_returns_zero(self):
        launcher = load_clean_bootstrap('app.bootstrap.launcher')
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                slow_child = FakeProcess(poll_value=None, wait_timeouts=1)
                fast_child = FakeProcess(poll_value=None)
                with self.launcher_runtime(
                        launcher, [slow_child, fast_child]) as rt:
                    fired = [False]

                    def on_sleep(_seconds, signum=signum):
                        if not fired[0]:
                            fired[0] = True
                            rt['handlers'][signum](signum, None)

                    rt['sleep'].side_effect = on_sleep
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        with self.assertRaises(SystemExit) as ctx:
                            launcher.main()

                self.assertEqual(ctx.exception.code, 0)
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(slow_child.terminated, 1)
                self.assertEqual(slow_child.killed, 1)
                self.assertEqual(slow_child.wait_calls, [10, None])
                self.assertEqual(fast_child.terminated, 1)
                self.assertEqual(fast_child.killed, 0)
                self.assertEqual(fast_child.wait_calls, [10])

    def test_umask_applied_inside_main_not_import(self):
        launcher = load_clean_bootstrap('app.bootstrap.launcher')
        with self.launcher_runtime(
                launcher, [FakeProcess(0), FakeProcess(0)]) as rt:
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit):
                    launcher.main()
        rt['umask'].assert_called_once_with(0o077)


if __name__ == '__main__':
    unittest.main()
